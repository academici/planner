// Compatibility and derived TypeScript types bridging generated planner contracts to the web UI.
export type {
  AbandonDraft,
  AbandonDraftResult,
  AddFile,
  AddFileResult,
  AddFileVersion,
  AddFileVersionResult,
  AddRepositoryRemote,
  AddRepositoryRemoteResult,
  ApproveIntent,
  ApproveIntentResult,
  ArchivePlan,
  ArchivePlanResult,
  ArchiveProject,
  ArchiveProjectResult,
  ArchiveWorkspace,
  ArchiveWorkspaceResult,
  AttachDecisionView,
  AttachRepository,
  AttachRepositoryResult,
  BindCheckout,
  BindCheckoutResult,
  BootstrapLocalOwner,
  BootstrapLocalOwnerResult,
  CandidateExtracted,
  CandidatePromoted,
  CandidateReviewed,
  CandidateStateChanged,
  CheckToolCall,
  CheckoutBindingVerified,
  CheckoutBound,
  CheckoutLocationView,
  ConfigChanged,
  ConfigLocked,
  ConfigUnlocked,
  ContextEventDraftAssembled,
  ContextEventManifestFinalized,
  CreatePlan,
  CreatePlanResult,
  CreatePrincipal,
  CreatePrincipalResult,
  CreateProject,
  CreateProjectResult,
  CreateToken,
  CreateTokenResult,
  CreateWorkspace,
  CreateWorkspaceResult,
  DenyIntent,
  DenyIntentResult,
  DesignPlan,
  DesignPlanResult,
  DetachRepository,
  DetachRepositoryResult,
  DiffRevisions,
  DisablePrincipal,
  DisablePrincipalResult,
  DraftAbandoned,
  DraftOpened,
  DraftRebased,
  DraftSaved,
  DraftView,
  EffectivePermissions,
  EffectivePermissionsView,
  EntityPageView,
  EntityView,
  ExchangePairingToken,
  ExchangePairingTokenResult,
  ExecutionEventDecisionAnswered,
  ExecutionEventDecisionRequested,
  ExecutionEventLeaseExpired,
  ExecutionEventPlanAccepted,
  ExecutionEventResultCarriedForward,
  ExecutionEventRunStarted,
  ExecutionEventRunTimedOut,
  ExecutionEventStageResultRecorded,
  ExecutionEventStageStarted,
  ExecutionEventTaskAdvanced,
  ExecutionEventTaskAssigned,
  ExecutionEventTaskStalled,
  ExpireIntents,
  ExpireIntentsResult,
  ExpireStagedBlobs,
  ExpireStagedBlobsResult,
  ExplainConfig,
  ExplainPermissions,
  ExplainPermissionsResult,
  ExportConfig,
  ExportConfigView,
  ExportSpecification,
  FileAdded,
  FileRestored,
  FileTrashed,
  FileVersionAdded,
  FindOrphanBlobs,
  FindOrphanBlobsView,
  GetDraft,
  GetEntity,
  GetFile,
  GetFileVersion,
  GetFileVersionView,
  GetFileView,
  GetGeneration,
  GetGenerationResult,
  GetHistory,
  GetHistoryView,
  GetHost,
  GetHostConfig,
  GetHostConfigResult,
  GetIntent,
  GetPlan,
  GetPrincipal,
  GetPrincipalView,
  GetProject,
  GetRevision,
  GetSchema,
  GetSchemaView,
  GetValue,
  GetValueView,
  GetWorkspace,
  GrantMembership,
  GrantMembershipResult,
  GraphImported,
  GraphIndexesView,
  HostRegistered,
  HostView,
  ImportConfig,
  ImportConfigResult,
  ImportSpecification,
  ImportSpecificationResult,
  IntentApprovalView,
  IntentApproved,
  IntentDenied,
  IntentExecutionStarted,
  IntentProposed,
  IntentResolved,
  IntentsView,
  LessonDeprecated,
  LessonPromoted,
  ListDrafts,
  ListDraftsResult,
  ListEntities,
  ListEntries,
  ListEntriesView,
  ListFileVersions,
  ListFileVersionsView,
  ListFiles,
  ListFilesView,
  ListHosts,
  ListHostsView,
  ListIntents,
  ListMemberships,
  ListMembershipsView,
  ListPendingNotes,
  ListPlans,
  ListPrincipals,
  ListPrincipalsView,
  ListProfilesResult,
  ListProjectRepositories,
  ListProjectRepositoriesView,
  ListProjects,
  ListProjectsView,
  ListRepositories,
  ListRepositoriesView,
  ListRevisions,
  ListTokens,
  ListTokensView,
  ListVaultNotes,
  ListWorkers,
  ListWorkersView,
  ListWorkspaces,
  ListWorkspacesView,
  LockValue,
  LockValueResult,
  MatchCheckout,
  MembershipGranted,
  MembershipRevoked,
  MemoryForgotten,
  MemoryRemembered,
  OpenDraft,
  OpenDraftResult,
  OpenFileVersionContent,
  OpenFileVersionContentView,
  PackInstalled,
  PackVersionUninstalled,
  PendingNotesView,
  PlanArchived,
  PlanCreated,
  PlanMarkdownView,
  PlanRefView,
  PlanRevisionPublished,
  PlanRevisionRestored,
  PlanStats,
  PlanStatsView,
  PlanView,
  PlansView,
  PreviewPublication,
  PrincipalCreated,
  PrincipalDisabled,
  ProjectArchived,
  ProjectCreated,
  ProjectView,
  ProposeIntent,
  ProposeIntentResult,
  PruneOrphanObjects,
  PruneOrphanObjectsResult,
  PublicationPreviewView,
  PublishRevision,
  PublishRevisionResult,
  PurgeNotes,
  PurgeNotesResult,
  ReadText,
  ReadyPreview,
  ReadyPreviewView,
  RebaseDraft,
  RebaseDraftResult,
  RecordCheckoutVerification,
  RecordCheckoutVerificationResult,
  RecordIntentOutcome,
  RecordIntentOutcomeResult,
  RecordNoteWritten,
  RecordNoteWrittenResult,
  RecordStagedBlob,
  RecordStagedBlobResult,
  RecordToolDecisions,
  RecordToolDecisionsResult,
  RecordWorkerHeartbeat,
  RecordWorkerHeartbeatResult,
  RegisterHost,
  RegisterHostResult,
  RegisterRepository,
  RegisterRepositoryResult,
  RegisterWorker,
  RegisterWorkerResult,
  RemoveValue,
  RemoveValueResult,
  RenderPlanMarkdown,
  RenderRunReport,
  RepositoryAttached,
  RepositoryDetached,
  RepositoryRegistered,
  RequeueNote,
  RequeueNoteResult,
  ResolveCheckout,
  ResolvePlanRef,
  ResourceQuarantined,
  ResourceReleased,
  ResourceVersionAdded,
  RestoreFile,
  RestoreFileResult,
  RestoreRevision,
  RestoreRevisionResult,
  RevisionView,
  RevisionsView,
  RevokeMembership,
  RevokeMembershipResult,
  RevokeToken,
  RevokeTokenResult,
  RotateToken,
  RotateTokenResult,
  RunReportView,
  RuntimesEventCapabilityVerificationRecorded,
  RuntimesEventHostRuntimesRecorded,
  SaveDraft,
  SaveDraftResult,
  SetValue,
  SetValueResult,
  SetWorkerState,
  SetWorkerStateResult,
  Simulate,
  SimulationView,
  SpecDiffView,
  SpecificationDoc,
  SpecificationExportView,
  StartIntentExecution,
  StartIntentExecutionResult,
  TextFragmentView,
  TokenCreatedPayload,
  TokenRevoked,
  TokenRotated,
  ToolDecisionView,
  TrashFile,
  TrashFileResult,
  UnlockValue,
  UnlockValueResult,
  UnsetValue,
  UnsetValueResult,
  ValidateDraft,
  ValidationReportView,
  VaultNoteQueued,
  VaultNoteWritten,
  VaultNotesView,
  WhoAmI,
  WhoAmIView,
  WorkerRegistered,
  WorkerStateChanged,
  WorkspaceArchived,
  WorkspaceCreated,
  WorkspaceView,
} from "./generated/contracts";
export * from "./generated/errors";
export { PLANNER_API_ROUTES, type ApiRouteSpec } from "./generated/openapi";

import { PLANNER_API_ROUTES } from "./generated/openapi";

export const API_ROUTES = {
  ...PLANNER_API_ROUTES,
  knowledge_search_memory: { method: "GET" as const, path: "/api/v1/projects/{project_id}/memory" },
  knowledge_remember: { method: "POST" as const, path: "/api/v1/projects/{project_id}/memory" },
  knowledge_list_memory: { method: "GET" as const, path: "/api/v1/projects/{project_id}/memory/entries" },
  knowledge_forget: { method: "POST" as const, path: "/api/v1/projects/{project_id}/memory/{entry_id}/forget" },
  knowledge_deprecate_lesson: { method: "POST" as const, path: "/api/v1/workspaces/{workspace_id}/lessons/{lesson_id}/deprecate" },
  learning_list_candidates: { method: "GET" as const, path: "/api/v1/workspaces/{workspace_id}/lesson-candidates" },
  learning_get_candidate: { method: "GET" as const, path: "/api/v1/workspaces/{workspace_id}/lesson-candidates/{candidate_id}" },
  learning_list_signals: { method: "GET" as const, path: "/api/v1/workspaces/{workspace_id}/lesson-candidates/{candidate_id}/signals" },
  learning_review_candidate: { method: "POST" as const, path: "/api/v1/workspaces/{workspace_id}/lesson-candidates/{candidate_id}/reviews" },
  learning_promote_candidate: { method: "POST" as const, path: "/api/v1/workspaces/{workspace_id}/lesson-candidates/{candidate_id}/promote" },
};

export interface AcceptDeviation {
  readonly "task_id": Uuid;
  readonly "scope": "criterion" | "finding" | "attention_verdict" | "coverage";
  readonly "reason": string;
  readonly "criterion_id"?: Uuid;
  readonly "finding_id"?: Uuid;
}

export interface AcceptDeviationResult {
  readonly "deviation_id": Uuid;
  readonly "task_status": string;
}

export interface ActivitySummary {
  readonly "schema": "urn:planner:learning:activity-summary:v1";
  readonly "source_kind": "attempt" | "client_session";
  readonly "source_key": string;
  readonly "outcome": "success" | "failure" | "unknown";
  readonly "observed_at": IsoDateTime;
  readonly "tools_total"?: number | null;
  readonly "reads_total"?: number | null;
  readonly "reads_unique"?: number | null;
  readonly "retrieval_calls"?: number | null;
  readonly "retrieval_result_chars"?: number | null;
  readonly "retrieval_repeated_queries"?: number | null;
  readonly "usage_input"?: number | null;
  readonly "usage_cache_read"?: number | null;
  readonly "usage_cache_write"?: number | null;
  readonly "protected_writes"?: readonly (string)[];
  readonly "workarounds"?: readonly (string)[];
  readonly "workflow_relaunches"?: readonly (ActivitySummaryWorkflowRelaunchesItem)[];
  readonly "top_rereads"?: readonly (ActivitySummaryTopRereadsItem)[];
  readonly "error_loops"?: readonly (ActivitySummaryErrorLoopsItem)[];
  readonly "files_changed"?: readonly (string)[];
  readonly "checks"?: readonly (ActivitySummaryChecksItem)[];
  readonly "cache_hit"?: number | null;
  readonly "agents"?: readonly (ActivitySummaryAgentsItem)[];
  readonly "context_window_tokens"?: number | null;
  readonly "adapter_id"?: string;
  readonly "adapter_version"?: string;
  readonly "parser_version"?: string;
  readonly "source_format"?: string;
  readonly "metric_coverage"?: { readonly [key: string]: "complete" | "partial" | "unknown" };
  readonly "task_outcome"?: "success" | "failure" | "unknown" | null;
  readonly "exposure_coverage"?: "complete" | "unknown";
  readonly "exposed_lesson_refs"?: readonly (ActivitySummaryExposedLessonRefsItem)[];
}

export interface ActivitySummaryAgentsItem {
  readonly "label": string;
  readonly "input_tokens": number | null;
  readonly "cache_read_tokens": number | null;
  readonly "messages": number | null;
}

export interface ActivitySummaryChecksItem {
  readonly "command": string | null;
  readonly "ok": boolean;
  readonly "origin": "agent_shell" | "check_execution";
  readonly "check_key"?: string | null;
}

export interface ActivitySummaryErrorLoopsItem {
  readonly "tool": string;
  readonly "length": number;
  readonly "snippet"?: string;
}

export interface ActivitySummaryExposedLessonRefsItem {
  readonly "id": Uuid;
  readonly "version": string;
  readonly "content_digest": string;
}

export interface ActivitySummaryTopRereadsItem {
  readonly "path": string;
  readonly "count": number;
}

export interface ActivitySummaryWorkflowRelaunchesItem {
  readonly "name": string;
  readonly "count": number;
  readonly "statuses": { readonly [key: string]: number };
}

export interface AddFileDefsStagedBlobRef {
  readonly "staged_blob_id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "digest": string;
  readonly "size": number;
  readonly "media_type": string;
}

export interface AnswerDecisionRequest {
  readonly "request_id": Uuid;
  readonly "answer": AnswerDecisionRequestAnswer;
  readonly "expected_revision": number;
  readonly "rationale"?: string;
}

export interface AnswerDecisionRequestAnswer {
  readonly "option_id"?: string;
  readonly "text"?: string;
  readonly "value"?: AnswerDecisionRequestDefsJsonValue;
}

export type AnswerDecisionRequestDefsJsonValue = string | number | boolean | null | readonly (AnswerDecisionRequestDefsJsonValue)[] | { readonly [key: string]: AnswerDecisionRequestDefsJsonValue };

export interface AnswerDecisionRequestResult {
  readonly "request_id": Uuid;
  readonly "state": string;
  readonly "task_status": string;
  readonly "next_action_kind": string;
  readonly "decision_record_id"?: Uuid;
}

export interface ApproveRevision {
  readonly "plan_id": Uuid;
  readonly "readiness_report_id": Uuid;
  readonly "reason": string;
}

export interface ApproveRevisionResult {
  readonly "visa_id": Uuid;
  readonly "revision_id": Uuid;
  readonly "readiness_report_id": Uuid;
  readonly "signed_at": IsoDateTime;
}

export interface AssignmentLeased {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "assignment_id": Uuid;
  readonly "task_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "worker_id": Uuid;
  readonly "host_id": Uuid;
  readonly "fencing_token": AssignmentLeasedDefsJsonValue;
  readonly "cause"?: AssignmentLeasedDefsCause;
}

export interface AssignmentLeasedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (AssignmentLeasedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface AssignmentLeasedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type AssignmentLeasedDefsJsonValue = string | number | boolean | null | readonly (AssignmentLeasedDefsJsonValue)[] | { readonly [key: string]: AssignmentLeasedDefsJsonValue };

export interface AttemptStarted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "task_id": Uuid;
  readonly "attempt_no": AttemptStartedDefsJsonValue;
  readonly "worker_id": Uuid;
  readonly "host_id": Uuid;
  readonly "cause"?: AttemptStartedDefsCause;
}

export interface AttemptStartedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (AttemptStartedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface AttemptStartedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type AttemptStartedDefsJsonValue = string | number | boolean | null | readonly (AttemptStartedDefsJsonValue)[] | { readonly [key: string]: AttemptStartedDefsJsonValue };

export interface AttemptView {
  readonly "attempt_id": Uuid;
  readonly "attempt_no": number;
  readonly "state": string;
  readonly "worker_id": Uuid | null;
  readonly "host_id": Uuid | null;
  readonly "started_at": IsoDateTime | null;
  readonly "finished_at": IsoDateTime | null;
  readonly "end_reason": string | null;
  readonly "stages": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
  readonly "steps": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
  readonly "outputs": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
  readonly "checks": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
  readonly "reviews": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
  readonly "findings": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
  readonly "effects": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
  readonly "recoveries": readonly ({ readonly [key: string]: AttemptViewDefsJsonValue })[];
}

export type AttemptViewDefsJsonValue = string | number | boolean | null | readonly (AttemptViewDefsJsonValue)[] | { readonly [key: string]: AttemptViewDefsJsonValue };

export interface AutopilotExplainView {
  readonly "status": { readonly [key: string]: AutopilotExplainViewDefsJsonValue };
  readonly "keys": readonly ({ readonly [key: string]: AutopilotExplainViewDefsJsonValue })[];
  readonly "stop_conditions": readonly ({ readonly [key: string]: AutopilotExplainViewDefsJsonValue })[];
  readonly "next_plan"?: { readonly [key: string]: AutopilotExplainViewDefsJsonValue };
}

export type AutopilotExplainViewDefsJsonValue = string | number | boolean | null | readonly (AutopilotExplainViewDefsJsonValue)[] | { readonly [key: string]: AutopilotExplainViewDefsJsonValue };

export interface AutopilotStateChanged {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "from": AutopilotStateChangedDefsJsonValue;
  readonly "to": AutopilotStateChangedDefsJsonValue;
  readonly "emergency": AutopilotStateChangedDefsJsonValue;
  readonly "by": AutopilotStateChangedDefsJsonValue;
  readonly "session_reset": AutopilotStateChangedDefsJsonValue;
  readonly "code"?: AutopilotStateChangedDefsJsonValue | null;
  readonly "previous_code"?: AutopilotStateChangedDefsJsonValue | null;
  readonly "run_id"?: Uuid | null;
  readonly "previous_counters"?: AutopilotStateChangedDefsJsonValue | null;
  readonly "reason"?: AutopilotStateChangedDefsJsonValue | null;
  readonly "cause"?: AutopilotStateChangedDefsCause;
}

export interface AutopilotStateChangedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (AutopilotStateChangedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface AutopilotStateChangedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type AutopilotStateChangedDefsJsonValue = string | number | boolean | null | readonly (AutopilotStateChangedDefsJsonValue)[] | { readonly [key: string]: AutopilotStateChangedDefsJsonValue };

export interface AutopilotStatusView {
  readonly "effective_state": string;
  readonly "state": string;
  readonly "emergency": boolean;
  readonly "current_run_id": Uuid | null;
  readonly "queue": readonly ({ readonly [key: string]: AutopilotStatusViewDefsJsonValue })[];
  readonly "counters": { readonly [key: string]: AutopilotStatusViewDefsJsonValue };
  readonly "stop_code": string | null;
  readonly "stop_detail": string | null;
  readonly "session_started_at": IsoDateTime | null;
}

export type AutopilotStatusViewDefsJsonValue = string | number | boolean | null | readonly (AutopilotStatusViewDefsJsonValue)[] | { readonly [key: string]: AutopilotStatusViewDefsJsonValue };

export interface BudgetExhausted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "dimension": BudgetExhaustedDefsJsonValue;
  readonly "scope": BudgetExhaustedDefsJsonValue;
  readonly "limit": BudgetExhaustedDefsJsonValue;
  readonly "spent": BudgetExhaustedDefsJsonValue;
  readonly "task_id"?: Uuid | null;
  readonly "cause"?: BudgetExhaustedDefsCause;
}

export interface BudgetExhaustedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (BudgetExhaustedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface BudgetExhaustedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type BudgetExhaustedDefsJsonValue = string | number | boolean | null | readonly (BudgetExhaustedDefsJsonValue)[] | { readonly [key: string]: BudgetExhaustedDefsJsonValue };

export interface CandidateSummaryView {
  readonly "candidate_id": Uuid;
  readonly "display_key": string;
  readonly "detector": "resolved_failure" | "workaround" | "pathology" | "workflow_relaunch";
  readonly "pathology_code": "file_reread" | "tool_error_loop" | "no_op_run" | "no_verify" | "cache_miss" | "retrieval_stuffing" | "protected_write" | "static_context" | "fanout" | null;
  readonly "kind": "heuristic" | "procedure" | "gotcha";
  readonly "trigger": string;
  readonly "state": "observed" | "candidate" | "promoted" | "rejected" | "deprecated";
  readonly "confidence": number;
  readonly "confidence_tier": "none" | "tentative" | "moderate" | "strong" | "core";
  readonly "n_total": number;
  readonly "curated_ready": boolean;
  readonly "conflicts_with": Uuid | null;
  readonly "updated_at": IsoDateTime;
}

export interface CandidateView {
  readonly "id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "scope_id": Uuid;
  readonly "display_key": string;
  readonly "detector": "resolved_failure" | "workaround" | "pathology" | "workflow_relaunch";
  readonly "pathology_code": "file_reread" | "tool_error_loop" | "no_op_run" | "no_verify" | "cache_miss" | "retrieval_stuffing" | "protected_write" | "static_context" | "fanout" | null;
  readonly "kind": "heuristic" | "procedure" | "gotcha";
  readonly "trigger": string;
  readonly "action": string;
  readonly "review_hint": string | null;
  readonly "meta": { readonly [key: string]: CandidateViewDefsJsonValue };
  readonly "evidence": readonly (CandidateViewDefsEvidenceRef)[];
  readonly "fingerprint": string;
  readonly "state": "observed" | "candidate" | "promoted" | "rejected" | "deprecated";
  readonly "s_total": number;
  readonly "n_total": number;
  readonly "known_outcome_total": number;
  readonly "unknown_outcome_total": number;
  readonly "independent_known_total": number;
  readonly "independent_success_total": number;
  readonly "exposed_total": number;
  readonly "exposure_unknown_total": number;
  readonly "tests_total": number;
  readonly "tests_passed": number;
  readonly "days_since": number;
  readonly "support_score": number;
  readonly "freshness": number;
  readonly "stale": boolean;
  readonly "review_status": "unreviewed" | "approved" | "edited" | "rejected";
  readonly "confidence": number;
  readonly "confidence_tier": "none" | "tentative" | "moderate" | "strong" | "core";
  readonly "curated_ready": boolean;
  readonly "conflicts_with_id": Uuid | null;
  readonly "proposed_update": { readonly [key: string]: CandidateViewDefsJsonValue } | null;
  readonly "lesson_id": Uuid | null;
  readonly "recomputed_at": IsoDateTime | null;
  readonly "row_version": number;
  readonly "gates": { readonly [key: string]: CandidateViewDefsJsonValue };
  readonly "reviews": readonly (CandidateViewDefsCandidateReview)[];
  readonly "proposals": readonly (CandidateViewDefsCandidateProposal)[];
  readonly "similar": readonly (CandidateViewSimilarItem)[];
  readonly "proposals_next"?: string | null;
  readonly "lesson_ref"?: Uuid | null;
}

export interface CandidateViewDefsCandidateProposal {
  readonly "id": Uuid;
  readonly "scope_id": Uuid;
  readonly "candidate_id": Uuid;
  readonly "source_candidate_id": Uuid;
  readonly "source_activity_id": Uuid;
  readonly "source_key": string;
  readonly "observed_at": IsoDateTime;
  readonly "received_at": IsoDateTime;
  readonly "kind": "heuristic" | "procedure" | "gotcha";
  readonly "trigger": string;
  readonly "action": string;
  readonly "fingerprint": string;
  readonly "detector_version": string;
  readonly "relation": "update" | "conflict";
}

export interface CandidateViewDefsCandidateReview {
  readonly "id": Uuid;
  readonly "candidate_id": Uuid;
  readonly "reviewer_id": Uuid;
  readonly "reviewer_kind": "human" | "service" | "worker";
  readonly "verdict": "approve" | "reject" | "edit" | "comment";
  readonly "note": string | null;
  readonly "edited_trigger": string | null;
  readonly "edited_action": string | null;
  readonly "edited_kind": "heuristic" | "procedure" | "gotcha" | null;
  readonly "proposal_id": Uuid | null;
  readonly "created_at": IsoDateTime;
}

export interface CandidateViewDefsEvidenceRef {
  readonly "kind": string;
  readonly "id": string;
}

export type CandidateViewDefsJsonValue = string | number | boolean | null | readonly (CandidateViewDefsJsonValue)[] | { readonly [key: string]: CandidateViewDefsJsonValue };

export interface CandidateViewSimilarItem {
  readonly "candidate_id": Uuid;
  readonly "tsim": number;
  readonly "asim": number;
}

export interface CandidatesView {
  readonly "items": readonly (CandidateSummaryView)[];
  readonly "next_cursor": string | null;
  readonly "has_more": boolean;
}

export type Capability = (typeof CapabilityValues)[number];

export const CapabilityValues = ["headless_execution", "structured_result", "stream_events", "session_resume", "tool_interception", "reliable_cancellation", "usage_reporting", "workspace_binding", "native_subagents", "mcp_support", "permission_flags", "sandbox_native", "effort_control", "model_selection", "config_isolation"] as const;

export interface CheckCompleted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "stage_record_id": Uuid;
  readonly "output_id": Uuid;
  readonly "round_no": CheckCompletedDefsJsonValue;
  readonly "results": readonly (CheckCompletedDefsJsonValue)[];
  readonly "cause": CheckCompletedDefsJsonValue;
}

export type CheckCompletedDefsJsonValue = string | number | boolean | null | readonly (CheckCompletedDefsJsonValue)[] | { readonly [key: string]: CheckCompletedDefsJsonValue };

export type CheckResult = CheckResultDefsCheckResult;

export interface CheckResultDefsCheckResult {
  readonly "check_id": string;
  readonly "target": "claude_code" | "codex" | "antigravity" | "cursor" | "gemini_cli" | "grok";
  readonly "level": string;
  readonly "title": string;
  readonly "detail": string;
  readonly "path": string | null;
  readonly "hint": string | null;
}

export type Classification = (typeof ClassificationValues)[number];

export const ClassificationValues = ["public", "internal", "confidential", "restricted"] as const;

export interface ContextDiffView {
  readonly "blocks": readonly ({ readonly [key: string]: ContextDiffViewDefsJsonValue })[];
  readonly "tokens": { readonly [key: string]: ContextDiffViewDefsJsonValue };
  readonly "counts": { readonly [key: string]: ContextDiffViewDefsJsonValue };
}

export type ContextDiffViewDefsJsonValue = string | number | boolean | null | readonly (ContextDiffViewDefsJsonValue)[] | { readonly [key: string]: ContextDiffViewDefsJsonValue };

export interface ContextExplainView {
  readonly "state": string;
  readonly "route": { readonly [key: string]: ContextExplainViewDefsJsonValue };
  readonly "runtime_self_loads": readonly ({ readonly [key: string]: ContextExplainViewDefsJsonValue })[];
  readonly "rows": readonly ({ readonly [key: string]: ContextExplainViewDefsJsonValue })[];
  readonly "excluded": readonly ({ readonly [key: string]: ContextExplainViewDefsJsonValue })[];
  readonly "budgets": { readonly [key: string]: ContextExplainViewDefsJsonValue };
  readonly "totals": { readonly [key: string]: ContextExplainViewDefsJsonValue };
  readonly "mode": string | null;
  readonly "skills_trace": { readonly [key: string]: ContextExplainViewDefsJsonValue };
  readonly "host_facts": { readonly [key: string]: ContextExplainViewDefsJsonValue } | null;
  readonly "diagnostics": readonly ({ readonly [key: string]: ContextExplainViewDefsJsonValue })[];
}

export type ContextExplainViewDefsJsonValue = string | number | boolean | null | readonly (ContextExplainViewDefsJsonValue)[] | { readonly [key: string]: ContextExplainViewDefsJsonValue };

export interface ContextTextView {
  readonly "text": string | null;
  readonly "available": boolean;
  readonly "prompt_file_version_id": Uuid | null;
}

export interface DecisionAnswered {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "request_id": Uuid;
  readonly "kind": DecisionAnsweredDefsJsonValue;
  readonly "answered_by_kind": DecisionAnsweredDefsJsonValue;
  readonly "record_as_plan_decision": DecisionAnsweredDefsJsonValue;
  readonly "decision_record_id"?: Uuid | null;
  readonly "question_key"?: DecisionAnsweredDefsJsonValue | null;
  readonly "cause"?: DecisionAnsweredDefsCause;
  readonly "rationale"?: string;
}

export interface DecisionAnsweredDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (DecisionAnsweredDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface DecisionAnsweredDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type DecisionAnsweredDefsJsonValue = string | number | boolean | null | readonly (DecisionAnsweredDefsJsonValue)[] | { readonly [key: string]: DecisionAnsweredDefsJsonValue };

export interface DecisionRequested {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "request_id": Uuid;
  readonly "kind": DecisionRequestedDefsJsonValue;
  readonly "audience": DecisionRequestedDefsJsonValue;
  readonly "blocking_code": DecisionRequestedDefsJsonValue;
  readonly "task_id"?: Uuid | null;
  readonly "category"?: DecisionRequestedDefsJsonValue | null;
  readonly "question_key"?: DecisionRequestedDefsJsonValue | null;
  readonly "cause"?: DecisionRequestedDefsCause;
}

export interface DecisionRequestedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (DecisionRequestedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface DecisionRequestedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type DecisionRequestedDefsJsonValue = string | number | boolean | null | readonly (DecisionRequestedDefsJsonValue)[] | { readonly [key: string]: DecisionRequestedDefsJsonValue };

export interface DecisionRequestsView {
  readonly "items": readonly ({ readonly [key: string]: DecisionRequestsViewDefsJsonValue })[];
  readonly "next_after": string | null;
}

export type DecisionRequestsViewDefsJsonValue = string | number | boolean | null | readonly (DecisionRequestsViewDefsJsonValue)[] | { readonly [key: string]: DecisionRequestsViewDefsJsonValue };

export interface DeprecateLesson {
  readonly "workspace_id": Uuid;
  readonly "lesson_id": Uuid;
  readonly "reason": string;
  readonly "expected_row_version": number;
}

export interface DeprecateLessonResult {
  readonly "lesson_id": Uuid;
  readonly "state": "curated" | "deprecated";
}

export interface DesiredProjectionView {
  readonly "project_id": Uuid;
  readonly "target": "claude_code" | "codex" | "antigravity" | "cursor" | "gemini_cli" | "grok";
  readonly "instructions_core": { readonly [key: string]: DesiredProjectionViewDefsJsonValue };
  readonly "instructions_project": { readonly [key: string]: DesiredProjectionViewDefsJsonValue };
  readonly "skills": readonly ({ readonly [key: string]: DesiredProjectionViewDefsJsonValue })[];
  readonly "permissions": { readonly [key: string]: DesiredProjectionViewDefsJsonValue };
  readonly "profile": "observe" | "workspace_contained" | "trusted_full_access";
  readonly "hook_modes": { readonly [key: string]: "off" | "warn" | "strict" };
  readonly "mcp_servers": { readonly [key: string]: { readonly [key: string]: DesiredProjectionViewDefsJsonValue } };
  readonly "agents": readonly ({ readonly [key: string]: DesiredProjectionViewDefsJsonValue })[];
  readonly "inputs_digest": string;
  readonly "config_generation": number;
  readonly "diagnostics": readonly ({ readonly [key: string]: DesiredProjectionViewDefsJsonValue })[];
  readonly "host_subscription_events": readonly (DesiredProjectionViewDefsHostSubscriptionEvent)[];
}

export interface DesiredProjectionViewDefsHostSubscriptionEvent {
  readonly "kind": "session_start" | "session_end" | "user_prompt" | "pre_tool" | "post_tool" | "pre_shell" | "post_shell" | "subagent_stop" | "stop" | "permission_request";
  readonly "classes": readonly ("enforcement" | "workflow" | "observation")[];
}

export type DesiredProjectionViewDefsJsonValue = string | number | boolean | null | readonly (DesiredProjectionViewDefsJsonValue)[] | { readonly [key: string]: DesiredProjectionViewDefsJsonValue };

export interface DeviationAccepted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "deviation_id": Uuid;
  readonly "task_id": Uuid;
  readonly "scope": DeviationAcceptedDefsJsonValue;
  readonly "by": DeviationAcceptedDefsJsonValue;
  readonly "cause"?: DeviationAcceptedDefsCause;
}

export interface DeviationAcceptedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (DeviationAcceptedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface DeviationAcceptedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type DeviationAcceptedDefsJsonValue = string | number | boolean | null | readonly (DeviationAcceptedDefsJsonValue)[] | { readonly [key: string]: DeviationAcceptedDefsJsonValue };

export interface DoctorResult {
  readonly "checks": readonly (CheckResult)[];
}

export interface Document {
  readonly "schema": "urn:planner:settings:document:v1";
  readonly "unset"?: readonly (string)[];
  readonly "lock"?: readonly (string)[];
  readonly "append"?: { readonly [key: string]: readonly (DocumentDefsJsonValue)[] };
  readonly "knowledge"?: DocumentKnowledge;
  readonly "runtimes"?: DocumentRuntimes;
  readonly "artifacts"?: DocumentArtifacts;
  readonly "exports"?: DocumentExports;
  readonly "budgets"?: DocumentBudgets;
  readonly "learning"?: DocumentLearning;
  readonly "workspace"?: DocumentWorkspace;
  readonly "events"?: DocumentEvents;
  readonly "planning"?: DocumentPlanning;
  readonly "extensions"?: DocumentExtensions;
  readonly "storage"?: DocumentStorage;
  readonly "modules"?: DocumentModules;
  readonly "checks"?: DocumentChecks;
  readonly "background"?: DocumentBackground;
  readonly "access"?: DocumentAccess;
  readonly "context"?: DocumentContext;
  readonly "ui"?: DocumentUi;
  readonly "logging"?: DocumentLogging;
  readonly "hooks"?: DocumentHooks;
  readonly "execution"?: DocumentExecution;
  readonly "plugins"?: DocumentPlugins;
  readonly "worker"?: DocumentWorker;
  readonly "integrations"?: DocumentIntegrations;
  readonly "policy"?: DocumentPolicy;
  readonly "api"?: DocumentApi;
  readonly "ecosystems"?: DocumentEcosystems;
}

export interface DocumentAccess {
  readonly "tokens"?: DocumentAccessTokens;
  readonly "audit"?: DocumentAccessAudit;
  readonly "auth"?: DocumentAccessAuth;
}

export interface DocumentAccessAudit {
  readonly "record_allowed"?: boolean;
}

export interface DocumentAccessAuth {
  readonly "touch_interval_seconds"?: number;
}

export interface DocumentAccessTokens {
  readonly "default_ttl_days"?: number;
  readonly "max_ttl_days"?: number;
  readonly "worker_ttl_hours"?: number;
  readonly "worker_rotate_before_hours"?: number;
  readonly "rotation_grace_minutes"?: number;
  readonly "assignment_permissions"?: readonly (string)[];
  readonly "assignment_ttl_slack_seconds"?: number;
}

export interface DocumentApi {
  readonly "bind"?: string;
  readonly "allowed_hosts"?: readonly (string)[];
  readonly "min_client_version"?: string;
  readonly "max_response_bytes"?: number;
  readonly "proxy"?: DocumentApiProxy;
  readonly "threadpool"?: DocumentApiThreadpool;
  readonly "shutdown"?: DocumentApiShutdown;
  readonly "cors"?: DocumentApiCors;
  readonly "limits"?: DocumentApiLimits;
  readonly "client"?: DocumentApiClient;
  readonly "page"?: DocumentApiPage;
  readonly "sse"?: DocumentApiSse;
  readonly "live"?: DocumentApiLive;
  readonly "mcp"?: DocumentApiMcp;
  readonly "schema_check_interval_seconds"?: number;
  readonly "worker"?: DocumentApiWorker;
}

export interface DocumentApiClient {
  readonly "timeout_seconds"?: number;
}

export interface DocumentApiCors {
  readonly "origins"?: readonly (string)[];
}

export interface DocumentApiLimits {
  readonly "max_body_bytes"?: number;
}

export interface DocumentApiLive {
  readonly "batch_ms"?: number;
  readonly "buffer_events"?: number;
}

export interface DocumentApiMcp {
  readonly "max_response_tokens"?: number;
}

export interface DocumentApiPage {
  readonly "default_limit"?: number;
  readonly "max_limit"?: number;
}

export interface DocumentApiProxy {
  readonly "trusted"?: boolean;
}

export interface DocumentApiShutdown {
  readonly "grace_seconds"?: number;
}

export interface DocumentApiSse {
  readonly "heartbeat_seconds"?: number;
  readonly "poll_ms"?: number;
  readonly "batch_size"?: number;
  readonly "max_streams_per_token"?: number;
  readonly "queue_size"?: number;
}

export interface DocumentApiThreadpool {
  readonly "size"?: number;
}

export interface DocumentApiWorker {
  readonly "max_long_polls"?: number;
}

export interface DocumentArtifacts {
  readonly "upload"?: DocumentArtifactsUpload;
  readonly "staging"?: DocumentArtifactsStaging;
  readonly "default_classification"?: "public" | "internal" | "confidential" | "restricted";
  readonly "safety"?: DocumentArtifactsSafety;
  readonly "grants"?: DocumentArtifactsGrants;
  readonly "blobs"?: DocumentArtifactsBlobs;
}

export interface DocumentArtifactsBlobs {
  readonly "backend"?: string;
}

export interface DocumentArtifactsGrants {
  readonly "default_ttl_minutes"?: number;
}

export interface DocumentArtifactsSafety {
  readonly "acknowledge_min_classification"?: "public" | "internal" | "confidential" | "restricted";
  readonly "secret_name_globs"?: readonly (string)[];
  readonly "max_text_scan_bytes"?: number;
}

export interface DocumentArtifactsStaging {
  readonly "ttl_hours"?: number;
  readonly "consumed_retention_days"?: number;
}

export interface DocumentArtifactsUpload {
  readonly "max_bytes"?: number;
}

export interface DocumentBackground {
  readonly "outbox_relay"?: DocumentBackgroundOutboxRelay;
  readonly "janitor"?: DocumentBackgroundJanitor;
  readonly "scheduler"?: DocumentBackgroundScheduler;
  readonly "lease_sweeper"?: DocumentBackgroundLeaseSweeper;
  readonly "timeout_enforcer"?: DocumentBackgroundTimeoutEnforcer;
  readonly "stall_detector"?: DocumentBackgroundStallDetector;
  readonly "autopilot"?: DocumentBackgroundAutopilot;
  readonly "memory_expirer"?: DocumentBackgroundMemoryExpirer;
}

export interface DocumentBackgroundAutopilot {
  readonly "interval_ms"?: number;
}

export interface DocumentBackgroundJanitor {
  readonly "interval_ms"?: number;
}

export interface DocumentBackgroundLeaseSweeper {
  readonly "interval_ms"?: number;
}

export interface DocumentBackgroundMemoryExpirer {
  readonly "interval_ms"?: number;
}

export interface DocumentBackgroundOutboxRelay {
  readonly "interval_ms"?: number;
  readonly "batch_size"?: number;
  readonly "max_lag_seconds"?: number;
}

export interface DocumentBackgroundScheduler {
  readonly "interval_ms"?: number;
}

export interface DocumentBackgroundStallDetector {
  readonly "interval_ms"?: number;
}

export interface DocumentBackgroundTimeoutEnforcer {
  readonly "interval_ms"?: number;
}

export interface DocumentBudgets {
  readonly "run"?: DocumentBudgetsRun;
  readonly "task"?: DocumentBudgetsTask;
  readonly "unknown_usage_policy"?: "charge_estimate" | "block";
  readonly "unknown_usage_charge_tokens"?: number;
  readonly "estimate"?: DocumentBudgetsEstimate;
}

export interface DocumentBudgetsEstimate {
  readonly "output_tokens"?: number;
  readonly "block_on_over"?: boolean;
}

export interface DocumentBudgetsRun {
  readonly "max_usd"?: number;
  readonly "max_tokens"?: number;
  readonly "max_wall_seconds"?: number;
  readonly "max_attempts"?: number;
  readonly "max_tool_calls"?: number;
  readonly "max_review_rounds"?: number;
}

export interface DocumentBudgetsTask {
  readonly "max_usd"?: number;
  readonly "max_tokens"?: number;
  readonly "warn_tokens"?: number;
  readonly "max_attempts"?: number;
  readonly "max_wall_seconds"?: number;
}

export interface DocumentChecks {
  readonly "env"?: DocumentChecksEnv;
  readonly "capture"?: DocumentChecksCapture;
  readonly "timeout"?: DocumentChecksTimeout;
  readonly "shell"?: DocumentChecksShell;
}

export interface DocumentChecksCapture {
  readonly "max_bytes"?: number;
  readonly "summary_chars"?: number;
}

export interface DocumentChecksEnv {
  readonly "base_allowlist"?: readonly (string)[];
}

export interface DocumentChecksShell {
  readonly "allowed"?: boolean;
}

export interface DocumentChecksTimeout {
  readonly "max_seconds"?: number;
}

export interface DocumentContext {
  readonly "max_total_tokens"?: number;
  readonly "window_fraction"?: number;
  readonly "allow_third_party"?: boolean;
  readonly "inherit_user_global"?: boolean;
  readonly "max_classification_for_runtime"?: "public" | "internal" | "confidential" | "restricted";
  readonly "store_host_block_content"?: boolean;
  readonly "output_language"?: string;
  readonly "token_estimator"?: "heuristic" | string;
  readonly "budget"?: DocumentContextBudget;
  readonly "block"?: DocumentContextBlock;
  readonly "skills"?: DocumentContextSkills;
  readonly "repo_instructions"?: DocumentContextRepoInstructions;
  readonly "history"?: DocumentContextHistory;
  readonly "memory"?: DocumentContextMemory;
  readonly "work_paths"?: DocumentContextWorkPaths;
  readonly "host_inputs"?: DocumentContextHostInputs;
  readonly "rules"?: DocumentContextRules;
  readonly "report"?: DocumentContextReport;
  readonly "research"?: DocumentContextResearch;
}

export interface DocumentContextBlock {
  readonly "max_tokens"?: number;
}

export interface DocumentContextBudget {
  readonly "core"?: number;
  readonly "supporting"?: number;
  readonly "retrieval"?: number;
}

export interface DocumentContextHistory {
  readonly "max_steps"?: number;
}

export interface DocumentContextHostInputs {
  readonly "max_bytes"?: number;
  readonly "file_max_bytes"?: number;
}

export interface DocumentContextMemory {
  readonly "enabled"?: boolean;
  readonly "top_k"?: number;
}

export interface DocumentContextRepoInstructions {
  readonly "mode"?: "none" | "constraints" | "full";
  readonly "max_bytes"?: number;
  readonly "max_files"?: number;
  readonly "files"?: readonly (string)[];
}

export interface DocumentContextReport {
  readonly "top_sources"?: number;
}

export interface DocumentContextResearch {
  readonly "sources"?: { readonly [key: string]: DocumentContextResearchSourcesEntryVariant1 | DocumentContextResearchSourcesEntryVariant2 };
  readonly "disabled_sources"?: readonly (string)[];
  readonly "fs_roots_allow"?: readonly (string)[];
  readonly "url_deny"?: readonly (string)[];
  readonly "allow_deep"?: boolean;
  readonly "max_documents"?: number;
  readonly "min_documents"?: number;
  readonly "excerpt_max_chars"?: number;
  readonly "query_max_chars"?: number;
  readonly "max_rounds"?: number;
  readonly "max_follow_up"?: number;
  readonly "cache"?: DocumentContextResearchCache;
}

export interface DocumentContextResearchCache {
  readonly "enabled"?: boolean;
  readonly "default_ttl_seconds"?: number;
  readonly "max_ttl_seconds"?: number;
}

export interface DocumentContextResearchSourcesEntryVariant1 {
  readonly "kind": string;
  readonly "tier": "local_docs" | "codegraph" | "external_search" | "deep_research";
  readonly "capabilities": readonly ("search" | "citations" | "synthesis" | "deep")[];
  readonly "protocol"?: "text-v0" | "json-v1";
  readonly "argv"?: readonly (string)[];
  readonly "tool"?: string;
  readonly "roots"?: readonly (string)[];
  readonly "url_allow"?: readonly (string)[];
  readonly "timeout_seconds"?: number;
  readonly "concurrency"?: number;
  readonly "order"?: number;
  readonly "ttl_seconds"?: number;
  readonly "trust_cap"?: "repository" | "external" | "third_party";
  readonly "classification"?: "public" | "internal" | "confidential" | "restricted";
  readonly "env_allow"?: readonly (string)[];
}

export interface DocumentContextResearchSourcesEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentContextRules {
  readonly "extra"?: readonly (string)[];
}

export interface DocumentContextSkills {
  readonly "budget_tokens"?: number;
  readonly "max_mode"?: "none" | "allowlist" | "auto";
  readonly "max_count"?: number;
}

export interface DocumentContextWorkPaths {
  readonly "max"?: number;
}

export interface DocumentDefsHookSubscription {
  readonly "class": "enforcement" | "observation" | "workflow";
  readonly "kind": "webhook" | "command" | "event_sink";
  readonly "execution_location": "host" | "control_plane";
  readonly "event_types": readonly (string)[];
  readonly "target": DocumentDefsHookSubscriptionTargetVariant1 | DocumentDefsHookSubscriptionTargetVariant2 | DocumentDefsHookSubscriptionTargetVariant3;
  readonly "id"?: string;
  readonly "enabled"?: boolean;
  readonly "timeout_ms"?: number;
  readonly "retry"?: DocumentDefsHookSubscriptionRetry;
  readonly "failure_policy"?: "deny" | "warn" | "retry";
}

export interface DocumentDefsHookSubscriptionRetry {
  readonly "max_attempts"?: number;
  readonly "backoff"?: DocumentDefsHookSubscriptionRetryBackoff;
}

export interface DocumentDefsHookSubscriptionRetryBackoff {
  readonly "initial_ms"?: number;
  readonly "factor"?: number;
  readonly "max_ms"?: number;
}

export interface DocumentDefsHookSubscriptionTargetVariant1 {
  readonly "url": string;
  readonly "secret": DocumentSecretRefText;
  readonly "previous_secret"?: DocumentSecretRefText | null;
  readonly "headers"?: { readonly [key: string]: string };
}

export interface DocumentDefsHookSubscriptionTargetVariant2 {
  readonly "argv": readonly (string)[];
  readonly "cwd"?: "checkout" | "state_dir";
  readonly "env_allow"?: readonly (string)[];
  readonly "env_refs"?: { readonly [key: string]: DocumentSecretRefText };
}

export interface DocumentDefsHookSubscriptionTargetVariant3 {
  readonly "sink_id": string;
  readonly "config": { readonly [key: string]: DocumentDefsJsonValue };
}

export type DocumentDefsJsonValue = string | number | boolean | null | readonly (DocumentDefsJsonValue)[] | { readonly [key: string]: DocumentDefsJsonValue };

export interface DocumentEcosystems {
  readonly "ids"?: readonly (string)[];
  readonly "hosts"?: readonly (string)[];
  readonly "deny_patterns"?: readonly (string)[];
}

export interface DocumentEvents {
  readonly "delivery"?: DocumentEventsDelivery;
  readonly "outbox"?: DocumentEventsOutbox;
}

export interface DocumentEventsDelivery {
  readonly "max_attempts"?: number;
  readonly "timeout_seconds"?: number;
  readonly "backoff_seconds"?: number;
  readonly "backoff_max_seconds"?: number;
  readonly "visibility_timeout_seconds"?: number;
}

export interface DocumentEventsOutbox {
  readonly "delivered_retention_hours"?: number;
}

export interface DocumentExecution {
  readonly "workflow"?: DocumentExecutionWorkflow;
  readonly "review"?: DocumentExecutionReview;
  readonly "readiness"?: DocumentExecutionReadiness;
  readonly "parallel"?: DocumentExecutionParallel;
  readonly "rework"?: DocumentExecutionRework;
  readonly "handoff"?: DocumentExecutionHandoff;
  readonly "gates"?: DocumentExecutionGates;
  readonly "attempts"?: DocumentExecutionAttempts;
  readonly "step"?: DocumentExecutionStep;
  readonly "checks"?: DocumentExecutionChecks;
  readonly "triage"?: DocumentExecutionTriage;
  readonly "scope"?: DocumentExecutionScope;
  readonly "evidence"?: DocumentExecutionEvidence;
  readonly "advisor"?: DocumentExecutionAdvisor;
  readonly "autonomy"?: DocumentExecutionAutonomy;
  readonly "questions"?: DocumentExecutionQuestions;
  readonly "consilium"?: DocumentExecutionConsilium;
  readonly "session"?: DocumentExecutionSession;
  readonly "lease"?: DocumentExecutionLease;
  readonly "scheduler"?: DocumentExecutionScheduler;
  readonly "materials"?: DocumentExecutionMaterials;
  readonly "timeouts"?: DocumentExecutionTimeouts;
  readonly "stall"?: DocumentExecutionStall;
  readonly "health"?: DocumentExecutionHealth;
  readonly "supervisor"?: DocumentExecutionSupervisor;
  readonly "retry"?: DocumentExecutionRetry;
  readonly "integration"?: DocumentExecutionIntegration;
  readonly "environment"?: DocumentExecutionEnvironment;
  readonly "workers"?: DocumentExecutionWorkers;
  readonly "run"?: DocumentExecutionRun;
  readonly "reconfigure"?: DocumentExecutionReconfigure;
  readonly "estimate"?: DocumentExecutionEstimate;
  readonly "scout"?: DocumentExecutionScout;
  readonly "kill_switch"?: boolean;
  readonly "worker"?: DocumentExecutionWorker;
  readonly "carry_forward"?: DocumentExecutionCarryForward;
  readonly "generation"?: DocumentExecutionGeneration;
  readonly "debug"?: DocumentExecutionDebug;
  readonly "research"?: DocumentExecutionResearch;
  readonly "autopilot"?: DocumentExecutionAutopilot;
}

export interface DocumentExecutionAdvisor {
  readonly "enabled"?: boolean;
  readonly "max_rounds"?: number;
  readonly "human_gate"?: readonly ("security" | "destructive" | "public_api" | "scope_expansion" | "product" | "legal" | "cost" | "data_loss")[];
  readonly "min_confidence"?: "low" | "medium" | "high";
}

export interface DocumentExecutionAttempts {
  readonly "on_exhausted"?: "escalate" | "fail";
}

export interface DocumentExecutionAutonomy {
  readonly "question_policy"?: "advisor" | "queue" | "defaults" | "deny";
  readonly "max_questions_per_task"?: number;
  readonly "category_audience"?: { readonly [key: string]: "advisor" | "owner" | DocumentExecutionAutonomyCategoryAudienceEntryVariant2 };
}

export interface DocumentExecutionAutonomyCategoryAudienceEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExecutionAutopilot {
  readonly "allowed"?: boolean;
  readonly "enabled"?: boolean;
  readonly "queue"?: readonly (string)[];
  readonly "max_runs"?: number;
  readonly "max_wall_seconds"?: number;
  readonly "max_no_progress_runs"?: number;
  readonly "max_auto_decisions"?: number;
  readonly "quota_wait_max_seconds"?: number;
  readonly "accept_advisories"?: boolean;
  readonly "max_waiting_runs"?: number;
  readonly "max_no_improvement_rounds"?: number;
  readonly "max_consecutive_failures"?: number;
  readonly "stop_on"?: readonly ("run_failed" | "task_failed" | "attention_verdict" | "deviation_accepted" | "quota_wait" | "readiness_advisories")[];
}

export interface DocumentExecutionCarryForward {
  readonly "allowed"?: boolean;
}

export interface DocumentExecutionChecks {
  readonly "error_retries"?: number;
  readonly "default_timeout_seconds"?: number;
  readonly "idle_timeout_seconds"?: number;
  readonly "reuse_green"?: boolean;
}

export interface DocumentExecutionConsilium {
  readonly "members"?: readonly (string)[];
  readonly "trigger"?: "low_confidence" | "always";
  readonly "aggregation"?: "majority";
  readonly "max_rounds"?: number;
}

export interface DocumentExecutionDebug {
  readonly "enabled"?: boolean;
}

export interface DocumentExecutionEnvironment {
  readonly "kind"?: "git_worktree" | "existing_checkout" | "managed_clone";
  readonly "clone_depth"?: number;
}

export interface DocumentExecutionEstimate {
  readonly "context_tokens"?: { readonly [key: string]: number | DocumentExecutionEstimateContextTokensEntryVariant2 };
}

export interface DocumentExecutionEstimateContextTokensEntryVariant2 {
  readonly "$unset": true;
}

export type DocumentExecutionEvidence = Record<string, never>;

export interface DocumentExecutionGates {
  readonly "phase_review"?: "off" | "on_risk" | "always";
}

export interface DocumentExecutionGeneration {
  readonly "command"?: readonly (string)[];
  readonly "check_command"?: readonly (string)[];
  readonly "paths"?: readonly (string)[];
}

export interface DocumentExecutionHandoff {
  readonly "max_findings"?: number;
  readonly "max_finding_chars"?: number;
  readonly "max_inline_evidence_bytes"?: number;
  readonly "max_total_bytes"?: number;
}

export interface DocumentExecutionHealth {
  readonly "hung_after_seconds"?: number;
  readonly "stall_repeat_n"?: number;
  readonly "wait_grace_seconds"?: number;
  readonly "run_warn_seconds"?: number;
}

export interface DocumentExecutionIntegration {
  readonly "branch"?: string;
  readonly "strategy"?: "squash" | "rebase" | "merge";
  readonly "commit_mode"?: "final_only" | "implementation_and_fixes" | "per_stage_attributed";
  readonly "base"?: string;
  readonly "exclude_paths"?: readonly (string)[];
  readonly "commit_scope"?: string;
  readonly "rerun_checks"?: boolean;
  readonly "slot_poll_seconds"?: number;
  readonly "slot_wait_max_seconds"?: number;
}

export interface DocumentExecutionLease {
  readonly "ttl_seconds"?: number;
  readonly "renew_every_seconds"?: number;
  readonly "reap_wait_seconds"?: number;
}

export interface DocumentExecutionMaterials {
  readonly "recheck_seconds"?: number;
}

export interface DocumentExecutionParallel {
  readonly "max_units"?: number;
  readonly "max_runs_per_project"?: number;
  readonly "waiting_counts"?: boolean;
}

export interface DocumentExecutionQuestions {
  readonly "on_expired"?: "keep_waiting" | "fail_task";
}

export interface DocumentExecutionReadiness {
  readonly "max_age_seconds"?: number;
  readonly "semantic_audit_allowed"?: boolean;
  readonly "require_coverage"?: boolean;
}

export interface DocumentExecutionReconfigure {
  readonly "allowed_keys"?: readonly (string)[];
}

export interface DocumentExecutionResearch {
  readonly "policy"?: "required" | "conditional" | "off";
}

export interface DocumentExecutionRetry {
  readonly "on_error"?: { readonly [key: string]: DocumentExecutionRetryOnErrorEntryVariant1 | DocumentExecutionRetryOnErrorEntryVariant2 };
  readonly "fallback_routes"?: readonly (DocumentExecutionRetryFallbackRoutesItem)[];
  readonly "provider_wait_max_seconds"?: number;
  readonly "budget_total_max"?: number;
}

export interface DocumentExecutionRetryFallbackRoutesItem {
  readonly "role"?: "scout" | "executor" | "reviewer" | "triager" | "advisor" | "researcher" | "registrar";
  readonly "runtime"?: string;
  readonly "model_class"?: "economy" | "implementation" | "frontier";
  readonly "effort"?: "low" | "medium" | "high" | "xhigh";
}

export interface DocumentExecutionRetryOnErrorEntryVariant1 {
  readonly "action": "stop" | "retry" | "retry_after" | "fallback_route" | "replan" | "reconcile";
  readonly "max"?: number;
}

export interface DocumentExecutionRetryOnErrorEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExecutionReview {
  readonly "request_workflow"?: string;
  readonly "max_rounds"?: number;
  readonly "final_correction"?: boolean;
  readonly "accept_findings_only"?: boolean;
  readonly "attention_policy"?: "triage" | "ask_owner";
  readonly "strategy"?: "per_task" | "risk_scored";
  readonly "grouping"?: "none" | "groups";
  readonly "followups_max"?: number;
  readonly "solo_paths"?: readonly (string)[];
  readonly "audit_scope"?: "corrected" | "full";
  readonly "profile"?: string;
  readonly "security_on_risk"?: boolean;
  readonly "risk"?: DocumentExecutionReviewRisk;
}

export interface DocumentExecutionReviewRisk {
  readonly "threshold"?: number;
  readonly "weights"?: { readonly [key: string]: number | DocumentExecutionReviewRiskWeightsEntryVariant2 };
  readonly "patterns"?: { readonly [key: string]: readonly (string)[] | DocumentExecutionReviewRiskPatternsEntryVariant2 };
  readonly "diff_lines"?: number;
  readonly "critical"?: readonly ("public_cli" | "schema" | "security" | "shared")[];
}

export interface DocumentExecutionReviewRiskPatternsEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExecutionReviewRiskWeightsEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExecutionRework {
  readonly "max_rounds"?: number;
}

export interface DocumentExecutionRun {
  readonly "on_task_failed"?: "continue" | "stop";
}

export interface DocumentExecutionScheduler {
  readonly "capability_wait_seconds"?: number;
}

export interface DocumentExecutionScope {
  readonly "outside_policy"?: "deviation" | "block";
}

export interface DocumentExecutionScout {
  readonly "mode"?: "off" | "auto" | "always";
}

export interface DocumentExecutionSession {
  readonly "max_resume_context_tokens"?: number;
}

export interface DocumentExecutionStall {
  readonly "idle_seconds"?: number;
}

export interface DocumentExecutionStep {
  readonly "max_result_retries"?: number;
  readonly "max_infra_retries"?: number;
}

export interface DocumentExecutionSupervisor {
  readonly "recover"?: "notify" | "stop_only" | "resume";
  readonly "max_recoveries"?: number;
  readonly "window_seconds"?: number;
  readonly "grace_seconds"?: number;
  readonly "diagnostic_snapshot"?: boolean;
}

export interface DocumentExecutionTimeouts {
  readonly "step_wall_seconds"?: number;
  readonly "role_wall_seconds"?: { readonly [key: string]: number | DocumentExecutionTimeoutsRoleWallSecondsEntryVariant2 };
  readonly "attempt_wall_seconds"?: number;
  readonly "stage_seconds"?: { readonly [key: string]: number | DocumentExecutionTimeoutsStageSecondsEntryVariant2 };
}

export interface DocumentExecutionTimeoutsRoleWallSecondsEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExecutionTimeoutsStageSecondsEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExecutionTriage {
  readonly "reverify"?: boolean;
  readonly "repro_timeout_seconds"?: number;
}

export interface DocumentExecutionWorker {
  readonly "min_version"?: string;
}

export interface DocumentExecutionWorkers {
  readonly "selector"?: readonly (string)[];
}

export interface DocumentExecutionWorkflow {
  readonly "profile"?: string;
  readonly "profile_by_work_kind"?: { readonly [key: string]: string | DocumentExecutionWorkflowProfileByWorkKindEntryVariant2 };
}

export interface DocumentExecutionWorkflowProfileByWorkKindEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExports {
  readonly "vault"?: DocumentExportsVault;
  readonly "notes"?: DocumentExportsNotes;
  readonly "docs"?: DocumentExportsDocs;
}

export interface DocumentExportsDocs {
  readonly "patterns"?: readonly (string)[];
  readonly "vault_subfolder"?: string;
  readonly "max_file_bytes"?: number;
}

export interface DocumentExportsNotes {
  readonly "plan_archived"?: boolean;
  readonly "run_finished"?: "off" | "failed_only" | "all";
  readonly "plans_folder"?: string;
  readonly "runs_folder"?: string;
  readonly "fallback_folder"?: string;
  readonly "max_suffix"?: number;
  readonly "pending_ttl_days"?: number;
  readonly "retention_days"?: number;
}

export interface DocumentExportsVault {
  readonly "path"?: string;
  readonly "candidates"?: readonly (string)[];
  readonly "projects_dir"?: string;
  readonly "lock_deadline_seconds"?: number;
  readonly "push_interval_seconds"?: number;
}

export interface DocumentExtensions {
  readonly "packs"?: DocumentExtensionsPacks;
  readonly "resources"?: DocumentExtensionsResources;
  readonly "compat"?: DocumentExtensionsCompat;
  readonly "install"?: DocumentExtensionsInstall;
  readonly "sync_on_start"?: boolean;
  readonly "role_profiles"?: { readonly [key: string]: string | DocumentExtensionsRoleProfilesEntryVariant2 };
  readonly "upstream"?: DocumentExtensionsUpstream;
}

export interface DocumentExtensionsCompat {
  readonly "on_incompatible"?: "quarantine" | "refuse";
  readonly "allowed_licenses"?: readonly (string)[];
  readonly "max_skill_tokens"?: number;
  readonly "max_steering_tokens"?: number;
  readonly "extra_known_tools"?: readonly (string)[];
}

export interface DocumentExtensionsInstall {
  readonly "max_archive_bytes"?: number;
  readonly "max_archive_files"?: number;
}

export interface DocumentExtensionsPacks {
  readonly "enabled"?: readonly (string)[];
  readonly "versions"?: { readonly [key: string]: string | DocumentExtensionsPacksVersionsEntryVariant2 };
  readonly "search_dirs"?: readonly (string)[];
  readonly "priority"?: { readonly [key: string]: number | DocumentExtensionsPacksPriorityEntryVariant2 };
}

export interface DocumentExtensionsPacksPriorityEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExtensionsPacksVersionsEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExtensionsResources {
  readonly "pinned"?: { readonly [key: string]: string | DocumentExtensionsResourcesPinnedEntryVariant2 };
}

export interface DocumentExtensionsResourcesPinnedEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExtensionsRoleProfilesEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentExtensionsUpstream {
  readonly "check_interval_days"?: number;
  readonly "fetch_timeout_seconds"?: number;
}

export interface DocumentHooks {
  readonly "subscriptions"?: { readonly [key: string]: DocumentDefsHookSubscription | DocumentHooksSubscriptionsEntryVariant2 };
  readonly "webhook"?: DocumentHooksWebhook;
  readonly "fanout"?: DocumentHooksFanout;
  readonly "host"?: DocumentHooksHost;
}

export interface DocumentHooksFanout {
  readonly "max_subscriptions_per_event"?: number;
}

export interface DocumentHooksHost {
  readonly "trusted"?: { readonly [key: string]: string | DocumentHooksHostTrustedEntryVariant2 };
  readonly "max_parallel"?: number;
  readonly "spool_max_items"?: number;
}

export interface DocumentHooksHostTrustedEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentHooksSubscriptionsEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentHooksWebhook {
  readonly "allow_http_loopback"?: boolean;
  readonly "allow_private_networks"?: boolean;
  readonly "max_response_bytes"?: number;
}

export interface DocumentIntegrations {
  readonly "targets"?: readonly ("claude_code" | "codex" | "antigravity" | "cursor" | "gemini_cli" | "grok")[];
  readonly "permission_profile"?: "observe" | "workspace_contained" | "trusted_full_access";
  readonly "bundles"?: readonly (string)[];
  readonly "conflict_suffix"?: string;
  readonly "trusted_full_access"?: DocumentIntegrationsTrustedFullAccess;
  readonly "instructions"?: DocumentIntegrationsInstructions;
  readonly "skills"?: DocumentIntegrationsSkills;
  readonly "mcp"?: DocumentIntegrationsMcp;
  readonly "agents"?: DocumentIntegrationsAgents;
  readonly "budget"?: DocumentIntegrationsBudget;
  readonly "desired"?: DocumentIntegrationsDesired;
  readonly "hooks"?: DocumentIntegrationsHooks;
  readonly "hook"?: DocumentIntegrationsHook;
}

export interface DocumentIntegrationsAgents {
  readonly "pack_prefix"?: string;
}

export interface DocumentIntegrationsBudget {
  readonly "first_turn"?: DocumentIntegrationsBudgetFirstTurn;
  readonly "skill_listing"?: DocumentIntegrationsBudgetSkillListing;
}

export interface DocumentIntegrationsBudgetFirstTurn {
  readonly "target"?: number;
  readonly "warn"?: number;
}

export interface DocumentIntegrationsBudgetSkillListing {
  readonly "fraction"?: number;
  readonly "context_window"?: number;
}

export interface DocumentIntegrationsDesired {
  readonly "max_bytes"?: number;
}

export interface DocumentIntegrationsHook {
  readonly "timeout_ms"?: number;
  readonly "cache_ttl_seconds"?: number;
}

export interface DocumentIntegrationsHooks {
  readonly "mode"?: { readonly [key: string]: "off" | "warn" | "strict" | DocumentIntegrationsHooksModeEntryVariant2 };
  readonly "changelog_files"?: readonly (string)[];
}

export interface DocumentIntegrationsHooksModeEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentIntegrationsInstructions {
  readonly "enabled"?: boolean;
  readonly "project_text"?: string;
}

export interface DocumentIntegrationsMcp {
  readonly "include_planner"?: boolean;
  readonly "servers"?: { readonly [key: string]: DocumentIntegrationsMcpServersEntryVariant1 | DocumentIntegrationsMcpServersEntryVariant2 };
}

export interface DocumentIntegrationsMcpServersEntryVariant1 {
  readonly "command"?: string;
  readonly "args"?: readonly (string)[];
  readonly "url"?: string;
  readonly "type"?: "stdio" | "http" | "sse";
  readonly "env_refs"?: { readonly [key: string]: DocumentSecretRefText };
  readonly "tool_count"?: number;
  readonly "enabled"?: boolean;
}

export interface DocumentIntegrationsMcpServersEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentIntegrationsSkills {
  readonly "enabled"?: boolean;
  readonly "include_core"?: boolean;
  readonly "presets"?: readonly (string)[];
  readonly "include"?: readonly (string)[];
  readonly "exclude"?: readonly (string)[];
}

export interface DocumentIntegrationsTrustedFullAccess {
  readonly "allowed"?: boolean;
}

export interface DocumentKnowledge {
  readonly "memory"?: DocumentKnowledgeMemory;
  readonly "digest"?: DocumentKnowledgeDigest;
  readonly "graph"?: DocumentKnowledgeGraph;
  readonly "code_graph"?: DocumentKnowledgeCodeGraph;
  readonly "lessons"?: DocumentKnowledgeLessons;
}

export interface DocumentKnowledgeCodeGraph {
  readonly "enabled"?: boolean;
  readonly "argv"?: readonly (string)[];
  readonly "index_argv"?: readonly (string)[];
  readonly "ignores"?: readonly (string)[];
  readonly "serena_schema_pin"?: string;
  readonly "stale_after_hours"?: number;
  readonly "keep_generations"?: number;
}

export interface DocumentKnowledgeDigest {
  readonly "budget_chars"?: number;
  readonly "item_max_chars"?: number;
}

export interface DocumentKnowledgeGraph {
  readonly "enabled"?: boolean;
  readonly "namespaces"?: readonly (string)[];
  readonly "max_depth"?: number;
  readonly "max_nodes"?: number;
  readonly "import_max_bytes"?: number;
}

export interface DocumentKnowledgeLessons {
  readonly "inject_min_confidence"?: number;
}

export interface DocumentKnowledgeMemory {
  readonly "default_ttl_hours"?: number;
  readonly "max_ttl_hours"?: number;
  readonly "max_chars"?: number;
  readonly "max_live_per_scope"?: number;
  readonly "recall_limit"?: number;
  readonly "recall_shared_limit"?: number;
  readonly "namespaces"?: readonly (string)[];
  readonly "retention_days"?: number;
  readonly "health_probe_ttl_seconds"?: number;
}

export interface DocumentLearning {
  readonly "signals"?: DocumentLearningSignals;
  readonly "sources"?: DocumentLearningSources;
  readonly "thresholds"?: DocumentLearningThresholds;
  readonly "confidence"?: DocumentLearningConfidence;
  readonly "detectors"?: DocumentLearningDetectors;
  readonly "consolidation"?: DocumentLearningConsolidation;
  readonly "recompute"?: DocumentLearningRecompute;
}

export interface DocumentLearningConfidence {
  readonly "alpha"?: number;
  readonly "beta"?: number;
  readonly "volume_k"?: number;
  readonly "decay_lambda"?: number;
}

export interface DocumentLearningConsolidation {
  readonly "shortlist_threshold"?: number;
  readonly "trigger_high"?: number;
  readonly "action_high"?: number;
  readonly "action_low"?: number;
}

export interface DocumentLearningDetectors {
  readonly "pathology_window"?: number;
  readonly "pathology_min_hits"?: number;
  readonly "similar_command"?: number;
  readonly "workflow_relaunch_min"?: number;
  readonly "reread_min_total"?: number;
  readonly "reread_ratio_max"?: number;
  readonly "error_loop_info_len"?: number;
  readonly "error_loop_attention_len"?: number;
  readonly "noop_min_tools"?: number;
  readonly "cache_hit_low"?: number;
  readonly "cache_miss_min_tokens"?: number;
  readonly "retrieval_in_share"?: number;
  readonly "retrieval_repeated_min"?: number;
  readonly "chars_per_token"?: number;
  readonly "static_min_msgs"?: number;
  readonly "static_window_share"?: number;
  readonly "static_max_tools"?: number;
  readonly "fanout_min_agents"?: number;
  readonly "fanout_max_files"?: number;
  readonly "extra_runner_patterns"?: readonly (string)[];
}

export interface DocumentLearningRecompute {
  readonly "interval_seconds"?: number;
}

export interface DocumentLearningSignals {
  readonly "enabled"?: boolean;
}

export interface DocumentLearningSources {
  readonly "client_sessions"?: boolean;
}

export interface DocumentLearningThresholds {
  readonly "candidate_min_n"?: number;
  readonly "candidate_min_n_floor"?: number;
  readonly "candidate_min_conf"?: number;
  readonly "curated_min_n"?: number;
  readonly "curated_min_conf"?: number;
  readonly "curated_min_passrate"?: number;
  readonly "deprecate_conf"?: number;
}

export interface DocumentLogging {
  readonly "level"?: "debug" | "info" | "warning" | "error";
  readonly "format"?: "json" | "text";
  readonly "file"?: string;
  readonly "component_levels"?: { readonly [key: string]: "debug" | "info" | "warning" | "error" | DocumentLoggingComponentLevelsEntryVariant2 };
  readonly "redact_patterns"?: readonly (string)[];
  readonly "retention_days"?: number;
  readonly "detail"?: "normal" | "debug";
  readonly "file_max_bytes"?: number;
  readonly "file_backups"?: number;
}

export interface DocumentLoggingComponentLevelsEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentModules {
  readonly "knowledge"?: DocumentModulesKnowledge;
  readonly "learning"?: DocumentModulesLearning;
  readonly "exports"?: DocumentModulesExports;
}

export interface DocumentModulesExports {
  readonly "enabled"?: boolean;
}

export interface DocumentModulesKnowledge {
  readonly "enabled"?: boolean;
}

export interface DocumentModulesLearning {
  readonly "enabled"?: boolean;
}

export interface DocumentPlanning {
  readonly "validation"?: DocumentPlanningValidation;
  readonly "references"?: DocumentPlanningReferences;
  readonly "design_audit"?: "none" | "required";
  readonly "defaults"?: DocumentPlanningDefaults;
  readonly "drafts"?: DocumentPlanningDrafts;
  readonly "aliases"?: DocumentPlanningAliases;
  readonly "display"?: DocumentPlanningDisplay;
}

export interface DocumentPlanningAliases {
  readonly "prefix"?: string;
}

export interface DocumentPlanningDefaults {
  readonly "route_class"?: "economy" | "implementation" | "frontier";
  readonly "route_effort"?: "low" | "medium" | "high" | "xhigh" | "max";
  readonly "review_mode"?: "required" | "self" | "waived";
}

export interface DocumentPlanningDisplay {
  readonly "tree_depth"?: number;
}

export interface DocumentPlanningDrafts {
  readonly "max_document_bytes"?: number;
  readonly "max_open"?: number;
}

export interface DocumentPlanningReferences {
  readonly "max_supersede_chain"?: number;
}

export interface DocumentPlanningValidation {
  readonly "require_acceptance_links"?: boolean;
  readonly "warn_unknown_skills"?: boolean;
  readonly "warn_unknown_models"?: boolean;
  readonly "heavy_text_kb"?: number;
  readonly "external_checks"?: boolean;
  readonly "external_failure"?: "warn" | "error";
  readonly "code_suffixes"?: readonly (string)[];
  readonly "heavy_check_markers"?: readonly (string)[];
}

export interface DocumentPlugins {
  readonly "allowed"?: readonly (string)[];
  readonly "control_plane_allowed"?: readonly (string)[];
  readonly "override_builtin"?: readonly (string)[];
  readonly "required"?: readonly (string)[];
}

export interface DocumentPolicy {
  readonly "default_profile"?: string;
  readonly "profiles"?: { readonly [key: string]: PolicyProfile | DocumentPolicyProfilesEntryVariant2 };
  readonly "restrictions"?: readonly (PermissionLayer)[];
  readonly "safe_dirs"?: readonly (string)[];
  readonly "interactive"?: DocumentPolicyInteractive;
  readonly "ceiling"?: DocumentPolicyCeiling;
  readonly "approval"?: DocumentPolicyApproval;
  readonly "intents"?: DocumentPolicyIntents;
  readonly "effects"?: DocumentPolicyEffects;
  readonly "access_capabilities"?: DocumentPolicyAccessCapabilities;
  readonly "task_authority"?: DocumentPolicyTaskAuthority;
  readonly "auto_approve"?: DocumentPolicyAutoApprove;
  readonly "host"?: DocumentPolicyHost;
  readonly "facts"?: DocumentPolicyFacts;
}

export interface DocumentPolicyAccessCapabilities {
  readonly "allowed"?: readonly ("secrets" | "docker_socket" | "external_services")[];
  readonly "granted"?: readonly ("secrets" | "docker_socket" | "external_services")[];
}

export interface DocumentPolicyApproval {
  readonly "required_for"?: readonly ("git_commit" | "git_push" | "pr_create" | "message" | "publish" | "fs_write_external")[];
  readonly "ttl_seconds"?: number;
  readonly "single_use"?: boolean;
}

export interface DocumentPolicyAutoApprove {
  readonly "mode"?: "strict" | "permissive" | "off";
}

export interface DocumentPolicyCeiling {
  readonly "network"?: "any" | "allowlist" | "none";
  readonly "network_allowlist"?: readonly (string)[];
  readonly "shell"?: boolean;
  readonly "external_effects"?: readonly ("git_commit" | "git_push" | "pr_create" | "message" | "publish" | "fs_write_external")[];
  readonly "isolation_profiles"?: readonly ("none" | "worktree" | "landlock" | "container" | string)[];
  readonly "commands_denylist"?: readonly (string)[];
}

export interface DocumentPolicyEffects {
  readonly "risk"?: { readonly [key: string]: "low" | "medium" | "high" | "critical" | DocumentPolicyEffectsRiskEntryVariant2 };
}

export interface DocumentPolicyEffectsRiskEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentPolicyFacts {
  readonly "max_entries"?: number;
  readonly "max_glob_matches"?: number;
}

export interface DocumentPolicyHost {
  readonly "allow_unconfined"?: boolean;
}

export interface DocumentPolicyIntents {
  readonly "proposal_ttl_seconds"?: number;
}

export interface DocumentPolicyInteractive {
  readonly "profile"?: string;
}

export interface DocumentPolicyProfilesEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentPolicyTaskAuthority {
  readonly "operations"?: readonly ("modify_write_set" | "modify_outside_write_set" | "delete_tracked" | "delete_own_untracked" | "delete_foreign_untracked" | "modify_git_dir" | "git_discard" | "git_push" | "git_force_push" | "forge_write" | "release_publish" | "secrets_access" | "docker_socket" | "external_services")[];
}

export interface DocumentRuntimes {
  readonly "allowed"?: readonly (string)[];
  readonly "preference"?: readonly (string)[];
  readonly "role_routing"?: { readonly [key: string]: DocumentRuntimesRoleRoutingEntryVariant1 | DocumentRuntimesRoleRoutingEntryVariant2 };
  readonly "role_min_class"?: { readonly [key: string]: "economy" | "implementation" | "frontier" | DocumentRuntimesRoleMinClassEntryVariant2 };
  readonly "binaries"?: { readonly [key: string]: string | DocumentRuntimesBinariesEntryVariant2 };
  readonly "extra_env_allow"?: { readonly [key: string]: readonly (string)[] | DocumentRuntimesExtraEnvAllowEntryVariant2 };
  readonly "admission"?: DocumentRuntimesAdmission;
  readonly "degraded"?: DocumentRuntimesDegraded;
  readonly "credentials"?: DocumentRuntimesCredentials;
  readonly "config_isolation"?: DocumentRuntimesConfigIsolation;
  readonly "claude_code"?: DocumentRuntimesClaudeCode;
  readonly "codex"?: DocumentRuntimesCodex;
  readonly "fake"?: DocumentRuntimesFake;
  readonly "catalog"?: DocumentRuntimesCatalog;
  readonly "transcript"?: DocumentRuntimesTranscript;
  readonly "detect"?: DocumentRuntimesDetect;
  readonly "routing"?: DocumentRuntimesRouting;
  readonly "capabilities"?: DocumentRuntimesCapabilities;
  readonly "models"?: DocumentRuntimesModels;
  readonly "session"?: DocumentRuntimesSession;
  readonly "host"?: DocumentRuntimesHost;
}

export interface DocumentRuntimesAdmission {
  readonly "new_implementation"?: DocumentRuntimesAdmissionNewImplementation;
  readonly "continuation"?: DocumentRuntimesAdmissionContinuation;
  readonly "bounded_fix"?: DocumentRuntimesAdmissionBoundedFix;
  readonly "scope_change"?: DocumentRuntimesAdmissionScopeChange;
  readonly "review"?: DocumentRuntimesAdmissionReview;
  readonly "final_close"?: DocumentRuntimesAdmissionFinalClose;
  readonly "research"?: DocumentRuntimesAdmissionResearch;
  readonly "advice"?: DocumentRuntimesAdmissionAdvice;
  readonly "auxiliary"?: DocumentRuntimesAdmissionAuxiliary;
}

export interface DocumentRuntimesAdmissionAdvice {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
}

export interface DocumentRuntimesAdmissionAuxiliary {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
}

export interface DocumentRuntimesAdmissionBoundedFix {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
  readonly "resume"?: "never" | "preferred" | "required";
  readonly "below_task_class"?: boolean;
  readonly "allowed_extra_paths"?: readonly (string)[];
  readonly "test_globs"?: readonly (string)[];
}

export interface DocumentRuntimesAdmissionContinuation {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
  readonly "resume"?: "never" | "preferred" | "required";
}

export interface DocumentRuntimesAdmissionFinalClose {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
}

export interface DocumentRuntimesAdmissionNewImplementation {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
}

export interface DocumentRuntimesAdmissionResearch {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
}

export interface DocumentRuntimesAdmissionReview {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
}

export interface DocumentRuntimesAdmissionScopeChange {
  readonly "min_class"?: "economy" | "implementation" | "frontier";
}

export interface DocumentRuntimesBinariesEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentRuntimesCapabilities {
  readonly "stale_policy"?: "warn" | "refuse";
  readonly "stale_after_days"?: number;
}

export interface DocumentRuntimesCatalog {
  readonly "max_age_days"?: number;
}

export interface DocumentRuntimesClaudeCode {
  readonly "allow_skip_permissions"?: boolean;
}

export interface DocumentRuntimesCodex {
  readonly "allow_full_access"?: boolean;
}

export interface DocumentRuntimesConfigIsolation {
  readonly "required"?: boolean;
}

export interface DocumentRuntimesCredentials {
  readonly "copy"?: { readonly [key: string]: boolean | DocumentRuntimesCredentialsCopyEntryVariant2 };
}

export interface DocumentRuntimesCredentialsCopyEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentRuntimesDegraded {
  readonly "allow"?: readonly (string)[];
}

export interface DocumentRuntimesDetect {
  readonly "on_worker_start"?: boolean;
}

export interface DocumentRuntimesExtraEnvAllowEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentRuntimesFake {
  readonly "script"?: string;
}

export interface DocumentRuntimesHost {
  readonly "enabled_runtimes"?: readonly (string)[];
  readonly "enabled_models"?: { readonly [key: string]: readonly (string)[] };
  readonly "route_substitutions"?: readonly (DocumentRuntimesHostRouteSubstitutionsItem)[];
}

export interface DocumentRuntimesHostRouteSubstitutionsItem {
  readonly "requested": DocumentRuntimesHostRouteSubstitutionsItemRequested;
  readonly "selected": DocumentRuntimesHostRouteSubstitutionsItemSelected;
}

export interface DocumentRuntimesHostRouteSubstitutionsItemRequested {
  readonly "runtime_id": string;
  readonly "model_id": string;
  readonly "effort": "low" | "medium" | "high" | "xhigh";
}

export interface DocumentRuntimesHostRouteSubstitutionsItemSelected {
  readonly "runtime_id": string;
  readonly "model_id": string;
  readonly "effort": "low" | "medium" | "high" | "xhigh";
}

export interface DocumentRuntimesModels {
  readonly "overrides"?: { readonly [key: string]: DocumentRuntimesModelsOverridesEntryVariant1 | DocumentRuntimesModelsOverridesEntryVariant2 };
}

export interface DocumentRuntimesModelsOverridesEntryVariant1 {
  readonly "input_usd_per_mtok"?: number;
  readonly "output_usd_per_mtok"?: number;
  readonly "cache_read_usd_per_mtok"?: number;
  readonly "context_window"?: number;
  readonly "tier"?: "economy" | "implementation" | "frontier";
  readonly "disabled"?: boolean;
}

export interface DocumentRuntimesModelsOverridesEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentRuntimesRoleMinClassEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentRuntimesRoleRoutingEntryVariant1 {
  readonly "runtime"?: string;
  readonly "model"?: string;
  readonly "model_class"?: "economy" | "implementation" | "frontier";
  readonly "effort"?: "low" | "medium" | "high" | "xhigh" | "max";
  readonly "fallback"?: readonly (string)[];
}

export interface DocumentRuntimesRoleRoutingEntryVariant2 {
  readonly "$unset": true;
}

export interface DocumentRuntimesRouting {
  readonly "unknown_model"?: "warn" | "refuse";
}

export interface DocumentRuntimesSession {
  readonly "resume"?: "auto" | "never";
  readonly "idle_timeout_seconds"?: number;
  readonly "result_grace_seconds"?: number;
  readonly "poll_interval_ms"?: number;
  readonly "max_stream_bytes"?: number;
}

export interface DocumentRuntimesTranscript {
  readonly "keep_reasoning"?: boolean;
}

export type DocumentSecretRefText = string;

export interface DocumentStorage {
  readonly "statement_timeout_ms"?: number;
  readonly "lock_timeout_ms"?: number;
  readonly "idle_in_transaction_timeout_ms"?: number;
  readonly "retry"?: DocumentStorageRetry;
  readonly "idempotency"?: DocumentStorageIdempotency;
}

export interface DocumentStorageIdempotency {
  readonly "ttl_hours"?: number;
}

export interface DocumentStorageRetry {
  readonly "max_attempts"?: number;
  readonly "backoff_ms"?: number;
}

export interface DocumentUi {
  readonly "theme"?: "system" | "light" | "dark";
  readonly "locale"?: "en" | "ru";
  readonly "time_display"?: "local" | "utc";
  readonly "open_browser"?: boolean;
  readonly "stale_after_seconds"?: number;
  readonly "plans"?: DocumentUiPlans;
  readonly "runs"?: DocumentUiRuns;
}

export interface DocumentUiPlans {
  readonly "tree_depth"?: number;
}

export interface DocumentUiRuns {
  readonly "live_stream"?: boolean;
}

export interface DocumentWorker {
  readonly "capacity"?: number;
  readonly "disk_min_bytes"?: number;
  readonly "labels"?: readonly (string)[];
  readonly "environments"?: DocumentWorkerEnvironments;
  readonly "isolation"?: DocumentWorkerIsolation;
  readonly "claim"?: DocumentWorkerClaim;
  readonly "git"?: DocumentWorkerGit;
  readonly "transcripts"?: DocumentWorkerTranscripts;
}

export interface DocumentWorkerClaim {
  readonly "poll_ms"?: number;
}

export interface DocumentWorkerEnvironments {
  readonly "retain"?: "never" | "failed" | "always";
  readonly "retain_days"?: number;
  readonly "kinds"?: readonly ("git_worktree" | "existing_checkout" | "managed_clone")[];
}

export interface DocumentWorkerGit {
  readonly "author_name"?: string;
  readonly "author_email"?: string;
  readonly "timeout_seconds"?: number;
  readonly "long_timeout_seconds"?: number;
  readonly "min_version"?: string;
  readonly "remote_env_allowlist"?: readonly (string)[];
  readonly "use_credential_helper"?: boolean;
}

export interface DocumentWorkerIsolation {
  readonly "available"?: readonly ("none" | "worktree" | "landlock" | "container" | string)[];
  readonly "default_profile"?: "none" | "worktree" | "landlock" | "container" | string;
  readonly "container"?: DocumentWorkerIsolationContainer;
}

export interface DocumentWorkerIsolationContainer {
  readonly "image"?: string;
  readonly "tmp_size"?: string;
  readonly "pids_limit"?: number;
  readonly "memory"?: string;
  readonly "cpus"?: number;
  readonly "network"?: string;
}

export interface DocumentWorkerTranscripts {
  readonly "retain_local_hours"?: number;
}

export interface DocumentWorkspace {
  readonly "locale"?: string;
  readonly "default_project"?: string;
  readonly "checkout"?: DocumentWorkspaceCheckout;
  readonly "repository"?: DocumentWorkspaceRepository;
  readonly "worker"?: DocumentWorkspaceWorker;
}

export interface DocumentWorkspaceCheckout {
  readonly "verify_on_resolve"?: boolean;
  readonly "stale_after_days"?: number;
  readonly "marker_path"?: string;
}

export interface DocumentWorkspaceRepository {
  readonly "allowed_remote_hosts"?: readonly (string)[];
}

export interface DocumentWorkspaceWorker {
  readonly "offline_after_seconds"?: number;
}

export interface EntityPageViewItemsItem {
  readonly "entity_id": Uuid;
  readonly "entity_kind": "phase" | "item" | "unit" | "requirement" | "criterion" | "check" | "decision" | "material";
  readonly "display_key": string;
  readonly "title": string;
  readonly "parent_id": Uuid | null;
  readonly "position": number;
  readonly "children_count": number;
}

export interface EntryView {
  readonly "entry_id": Uuid;
  readonly "scope": EntryViewDefsScopeRef;
  readonly "key": string;
  readonly "op": "set" | "unset" | "append";
  readonly "locked": boolean;
  readonly "row_version": number;
  readonly "updated_at": IsoDateTime;
  readonly "updated_by": Uuid;
  readonly "value"?: unknown;
  readonly "reason"?: string;
}

export interface EntryViewDefsScopeRef {
  readonly "level": "instance" | "workspace" | "project" | "plan" | "run" | "host";
  readonly "scope_id"?: Uuid;
  readonly "label"?: string;
}

export type ErrorClass = (typeof ErrorClassValues)[number];

export const ErrorClassValues = ["authentication", "authorization", "quota", "rate_limit", "invalid_request", "model_unavailable", "content_policy", "transport", "provider_internal", "timeout", "context_limit", "crash", "cancelled", "unknown"] as const;

export interface EventEnvelope {
  readonly "id": Uuid;
  readonly "type": string;
  readonly "schema_version": number;
  readonly "stream_kind": "workspace" | "project" | "plan" | "run" | "file" | "pack" | "config" | "principal" | "host" | "intent" | "projection" | "memory" | "lesson" | "candidate" | "runtime" | "hook_delivery" | "vault_note";
  readonly "stream_id": Uuid;
  readonly "stream_seq": number;
  readonly "correlation_id": string;
  readonly "occurred_at": IsoDateTime;
  readonly "recorded_at": IsoDateTime;
  readonly "payload": Readonly<Record<string, unknown>>;
  readonly "workspace_id"?: Uuid | null;
  readonly "workspace_seq"?: number | null;
  readonly "actor_id"?: Uuid | null;
  readonly "request_id"?: string | null;
  readonly "causation_id"?: string | null;
  readonly "parent_causation_id"?: string | null;
  readonly "global_position"?: number | null;
}

export interface ExecutionDetailView {
  readonly "run_id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "plan_id": Uuid | null;
  readonly "revision_id": Uuid | null;
  readonly "row_version": number;
  readonly "workflow"?: ExecutionDetailViewWorkflow;
  readonly "checkpoint"?: ExecutionDetailViewCheckpoint;
  readonly "restart"?: ExecutionDetailViewRestart;
}

export interface ExecutionDetailViewCheckpoint {
  readonly "leased_claim": boolean;
  readonly "unfinished_stage": boolean;
  readonly "open_recovery": boolean;
  readonly "changes": readonly (ExecutionDetailViewCheckpointChangesItem)[];
}

export interface ExecutionDetailViewCheckpointChangesItem {
  readonly "key": string;
  readonly "locked": boolean;
  readonly "ceiling": number;
}

export interface ExecutionDetailViewRestart {
  readonly "eligible": boolean;
  readonly "requires_attempts_override": boolean;
}

export interface ExecutionDetailViewWorkflow {
  readonly "key": string;
  readonly "version": string;
  readonly "resource_version_id": Uuid;
  readonly "digest": string;
}

export interface ExpireMemory {
  readonly "batch"?: number;
}

export interface ExpireMemoryResult {
  readonly "expired": number;
  readonly "purged": number;
}

export interface ExplainReport {
  readonly "schema": "urn:planner:config:explain:v1";
  readonly "scope": ExplainReportDefsScopeRef;
  readonly "chain": readonly (ExplainReportDefsLayerRef)[];
  readonly "generation": number;
  readonly "digest": string;
  readonly "keys": readonly (ExplainReportDefsKeyReport)[];
  readonly "chain_kind"?: "work" | "host";
  readonly "pack_generation"?: number;
  readonly "diagnostics"?: readonly (ExplainReportDefsDiagnostic)[];
  readonly "snapshot_schema"?: "urn:planner:config:frozen:v1";
  readonly "registry_digest"?: string;
  readonly "interpretation"?: "known" | "unknown";
}

export interface ExplainReportDefsContribution {
  readonly "layer": ExplainReportDefsLayerRef;
  readonly "op": "set" | "unset" | "append" | "default";
  readonly "status": "winner" | "used" | "shadowed" | "ignored";
  readonly "value"?: unknown;
  readonly "locked"?: boolean;
  readonly "ceiling"?: unknown;
  readonly "ceiling_from"?: ExplainReportDefsLayerRef;
  readonly "reason"?: "locked_above" | "scope_not_allowed" | "narrowing_violation" | "override_not_allowed" | "op_not_allowed" | "pack_not_allowed";
}

export interface ExplainReportDefsDiagnostic {
  readonly "code": string;
  readonly "severity": "error" | "warning" | "info";
  readonly "message": string;
  readonly "key"?: string;
  readonly "layer"?: ExplainReportDefsLayerRef;
}

export interface ExplainReportDefsKeyReport {
  readonly "key": string;
  readonly "present": boolean;
  readonly "merge": null | "replace" | "deep_merge" | "append" | "append_unique" | "union" | "narrow";
  readonly "reload": null | "live" | "run_frozen" | "restart";
  readonly "sensitivity": null | "public" | "internal" | "secret";
  readonly "contributions": readonly (ExplainReportDefsContribution)[];
  readonly "value"?: unknown;
  readonly "winner"?: ExplainReportDefsLayerRef;
  readonly "locked_by"?: ExplainReportDefsLayerRef;
  readonly "base"?: ExplainReportDefsLayerRef;
  readonly "interpretation"?: "known" | "unknown";
  readonly "provenance"?: string;
  readonly "valid"?: boolean;
  readonly "diagnostics"?: readonly (ExplainReportDefsDiagnostic)[];
}

export interface ExplainReportDefsLayerRef {
  readonly "level": "default" | "pack" | "instance" | "workspace" | "project" | "plan" | "run" | "host" | "invocation" | "run_bundle" | "process";
  readonly "scope_id"?: Uuid;
  readonly "label"?: string;
  readonly "pack_id"?: string;
  readonly "pack_priority"?: number;
  readonly "source"?: string;
  readonly "entry_id"?: Uuid;
  readonly "row_version"?: number;
}

export interface ExplainReportDefsScopeRef {
  readonly "level": "instance" | "workspace" | "project" | "plan" | "run" | "host";
  readonly "scope_id"?: Uuid;
  readonly "label"?: string;
}

export interface ExtractCandidates {
  readonly "summary": ActivitySummary;
  readonly "project_id": Uuid;
  readonly "run_id"?: Uuid;
  readonly "task_id"?: Uuid;
  readonly "attempt_id"?: Uuid;
}

export interface ExtractCandidatesResult {
  readonly "activity_record_id": Uuid;
  readonly "created": readonly (Uuid)[];
  readonly "signaled": readonly (Uuid)[];
}

export type FileOrigin = (typeof FileOriginValues)[number];

export const FileOriginValues = ["upload", "evidence", "transcript", "patch", "report", "import", "capture"] as const;

export interface FileVersionView {
  readonly "file_version_id": Uuid;
  readonly "version_no": number;
  readonly "original_filename": string;
  readonly "size_bytes": number;
  readonly "digest": string;
  readonly "declared_media_type": string | null;
  readonly "detected_media_type": string;
  readonly "created_at": IsoDateTime;
  readonly "created_by": Uuid;
  readonly "safety_verdict": "ok" | "warn" | "block";
}

export interface FixBriefView {
  readonly "document": { readonly [key: string]: FixBriefViewDefsJsonValue };
  readonly "full_report_file_version_id": Uuid;
}

export type FixBriefViewDefsJsonValue = string | number | boolean | null | readonly (FixBriefViewDefsJsonValue)[] | { readonly [key: string]: FixBriefViewDefsJsonValue };

export interface Forget {
  readonly "project_id": Uuid | null;
  readonly "entry_id"?: Uuid;
  readonly "scope"?: ForgetScope;
  readonly "kind"?: "active_handoff";
}

export interface ForgetResult {
  readonly "forgotten": number;
}

export interface ForgetScope {
  readonly "kind": "project" | "namespace" | "global";
  readonly "namespace"?: string;
}

export interface GetCandidate {
  readonly "workspace_id": Uuid;
  readonly "candidate_id": Uuid;
  readonly "proposals_after"?: string | null;
  readonly "proposals_limit"?: number;
}

export interface GetHookPolicy {
  readonly "project_id": Uuid;
  readonly "target": "claude_code" | "codex" | "antigravity" | "cursor" | "gemini_cli" | "grok";
  readonly "include_capabilities"?: boolean;
  readonly "include_git_read_network"?: boolean;
}

export interface GetLesson {
  readonly "workspace_id": Uuid;
  readonly "lesson_id": Uuid;
}

export interface GraphNeighbors {
  readonly "workspace_id": Uuid;
  readonly "node_key": string;
  readonly "edge_types"?: readonly ("uses" | "knows" | "relates_to" | "belongs_to" | "depends_on" | "provided_by" | "requires" | "references")[];
  readonly "at_revision"?: string;
  readonly "depth"?: number;
  readonly "direction"?: "in" | "out" | "both";
  readonly "project_id"?: Uuid;
}

export interface GraphPath {
  readonly "workspace_id": Uuid;
  readonly "src_key": string;
  readonly "dst_key": string;
  readonly "edge_types"?: readonly ("uses" | "knows" | "relates_to" | "belongs_to" | "depends_on" | "provided_by" | "requires" | "references")[];
  readonly "at_revision"?: string;
  readonly "direction"?: "in" | "out" | "both";
  readonly "project_id"?: Uuid;
}

export interface GraphStats {
  readonly "workspace_id": Uuid;
  readonly "project_id"?: Uuid;
}

export interface GraphSubgraph {
  readonly "workspace_id": Uuid;
  readonly "roots": readonly (string)[];
  readonly "edge_types"?: readonly ("uses" | "knows" | "relates_to" | "belongs_to" | "depends_on" | "provided_by" | "requires" | "references")[];
  readonly "at_revision"?: string;
  readonly "depth"?: number;
  readonly "direction"?: "in" | "out" | "both";
}

export interface Health {
  readonly "status": "live" | "ready" | "not_ready";
  readonly "checks"?: HealthChecks;
}

export interface HealthChecks {
  readonly "database": "ok" | "fail";
  readonly "schema": "ok" | "not_migrated" | "too_new" | "invalid";
  readonly "background": "ok" | "fail";
}

export interface HistoryPage {
  readonly "run_id": Uuid;
  readonly "through_seq": number;
  readonly "builder_version": 1;
  readonly "scanned_through_seq": number;
  readonly "entries": readonly (HistoryPageDefsEntry)[];
  readonly "next_after": string | null;
  readonly "coverage": "complete" | "partial" | "unavailable";
}

export interface HistoryPageDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (HistoryPageDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface HistoryPageDefsEdge {
  readonly "kind": "contains" | "triggers" | "consumes" | "produces" | "evaluates" | "reworks" | "retries" | "supersedes" | "reuses" | "approved_by" | "observed_by";
  readonly "source": HistoryPageDefsNodeRef;
  readonly "target": HistoryPageDefsNodeRef;
}

export interface HistoryPageDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export interface HistoryPageDefsEntry {
  readonly "seq": number;
  readonly "event_id": Uuid;
  readonly "event_type": string;
  readonly "occurred_at": IsoDateTime;
  readonly "recorded_at": IsoDateTime;
  readonly "nodes": readonly (HistoryPageDefsNode)[];
  readonly "edges": readonly (HistoryPageDefsEdge)[];
  readonly "coverage": "complete" | "partial" | "unavailable";
  readonly "reason_codes": readonly ("NO_HISTORY_DELTA" | "LEGACY_FIELDS_MISSING" | "UNSUPPORTED_EVENT_TYPE" | "PAYLOAD_UNREPRESENTABLE" | "FOREIGN_REFERENCE_RESTRICTED" | "OBSERVATION_UNAVAILABLE" | "BINDING_MISMATCH")[];
  readonly "cause"?: HistoryPageDefsCause;
  readonly "monitor_evaluation"?: HistoryPageDefsEntryMonitorEvaluation;
  readonly "wait"?: HistoryPageDefsEntryWait;
}

export interface HistoryPageDefsEntryMonitorEvaluation {
  readonly "evaluation_id": string;
  readonly "monitor_id": "scheduler" | "lease_sweeper" | "timeout_enforcer" | "stall_detector" | "autopilot";
  readonly "rule_id": string;
  readonly "rule_version": string;
  readonly "target_stage_record_id": Uuid | null;
  readonly "fencing_token": number | null;
  readonly "thresholds": readonly (HistoryPageDefsEntryMonitorEvaluationThresholdsItem)[];
  readonly "config_digest": string;
  readonly "input_watermark": number;
  readonly "input_coverage": "complete" | "partial" | "unavailable";
  readonly "last_signal_at": IsoDateTime | null;
  readonly "scheduled_at": IsoDateTime;
  readonly "started_at": IsoDateTime;
  readonly "finished_at": IsoDateTime;
  readonly "verdict": "healthy" | "waiting" | "suspected" | "unknown" | "action_required" | "error";
  readonly "action": "none" | "snapshot" | "cancel" | "recover" | "pause";
  readonly "action_request_id": string | null;
  readonly "recovery_record_id": Uuid | null;
  readonly "reason_code": string;
  readonly "config_generation": number;
  readonly "recovery_mode": "notify" | "stop_only" | "resume" | null;
}

export interface HistoryPageDefsEntryMonitorEvaluationThresholdsItem {
  readonly "key": string;
  readonly "value": number | boolean;
}

export interface HistoryPageDefsEntryWait {
  readonly "previous_code": string | null;
  readonly "code": string | null;
  readonly "started_at": IsoDateTime | null;
  readonly "finished_at": IsoDateTime | null;
}

export interface HistoryPageDefsNode {
  readonly "ref": HistoryPageDefsNodeRef;
  readonly "coverage": "complete" | "partial" | "unavailable";
  readonly "parent"?: HistoryPageDefsNodeRef | null;
  readonly "state"?: "abandoned" | "accepted" | "answered" | "applied" | "assigned" | "assumed" | "awaiting_decision" | "blocked" | "cancelled" | "checking" | "completed" | "confirmed" | "context_draft" | "created" | "deferred" | "denied" | "error" | "executing" | "expired" | "failed" | "integrating" | "intended" | "interrupted" | "manual_pending" | "not_needed" | "open" | "outcome_unknown" | "ownership_lost" | "passed" | "paused" | "pending" | "preparing" | "ready" | "rejected" | "resolved" | "reviewing" | "rework_required" | "running" | "sealed" | "skipped" | "stale" | "started" | "submitted" | "succeeded" | "superseded" | "unknown" | "waiting" | "waived";
  readonly "task_id"?: Uuid;
  readonly "attempt_id"?: Uuid;
  readonly "stage_record_id"?: Uuid;
  readonly "plan_revision_id"?: Uuid;
  readonly "entity_id"?: Uuid;
  readonly "role"?: "scout" | "executor" | "reviewer" | "triager" | "advisor" | "researcher" | "registrar";
  readonly "mode"?: "normal" | "retry" | "rework" | "final_correction" | "continue_with_answer" | "resume_interrupted" | "retriage_with_advice" | "reconcile";
  readonly "round_no"?: number;
  readonly "reason_code"?: string;
  readonly "advance_rule"?: string;
  readonly "input_digest"?: string;
  readonly "route_snapshot"?: RouteSnapshot;
  readonly "runtime_observation"?: HistoryPageRuntimeObservationDto | null;
  readonly "task_kind"?: "unit" | "item" | "item_gate" | "phase_gate" | "plan_acceptance" | "integration" | "followup" | "group_review" | "plan_audit" | "adhoc";
  readonly "timing"?: HistoryPageDefsNodeTiming;
  readonly "binding_consistency"?: "matched" | "mismatch" | "unavailable";
}

export interface HistoryPageDefsNodeRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id"?: Uuid;
  readonly "visibility"?: "local" | "unloaded" | "foreign_opaque";
}

export interface HistoryPageDefsNodeTiming {
  readonly "started_at": IsoDateTime | null;
  readonly "finished_at": IsoDateTime | null;
  readonly "duration_ms": number | null;
  readonly "clock_domain_id": Uuid | null;
  readonly "basis": "db_transition" | "host_monotonic" | "provider_claim" | "unknown";
}

export type HistoryPageDefsNullableCounter = number | null;

export type HistoryPageDefsNullableDigest = string | null;

export type HistoryPageDefsNullableUtc = IsoDateTime | null;

export type HistoryPageDefsNullableVersion = string | null;

export interface HistoryPageRuntimeObservationDto {
  readonly "schema": "urn:planner:runtimes:runtime-observation:v1";
  readonly "request_id": Uuid;
  readonly "binding": HistoryPageRuntimeObservationDtoBinding;
  readonly "timing": HistoryPageRuntimeObservationDtoTiming;
  readonly "capture": HistoryPageRuntimeObservationDtoCapture;
  readonly "tools": HistoryPageRuntimeObservationDtoTools;
}

export interface HistoryPageRuntimeObservationDtoBinding {
  readonly "runtime_id": string;
  readonly "runtime_version": HistoryPageDefsNullableVersion;
  readonly "adapter_version": HistoryPageDefsNullableVersion;
  readonly "executable_sha256": HistoryPageDefsNullableDigest;
  readonly "verification_key": HistoryPageDefsNullableDigest;
  readonly "provider_reported_model": string | null;
  readonly "model_source": "provider_stream" | "unavailable";
  readonly "observed_effort"?: "low" | "medium" | "high" | "xhigh" | null;
}

export interface HistoryPageRuntimeObservationDtoCapture {
  readonly "coverage": "complete" | "partial" | "unavailable";
  readonly "bytes_seen": HistoryPageDefsNullableCounter;
  readonly "bytes_retained": HistoryPageDefsNullableCounter;
  readonly "bytes_dropped": HistoryPageDefsNullableCounter;
  readonly "truncated": boolean | null;
  readonly "gaps": readonly ("capture_gap" | "live_delivery_gap" | "provider_sequence_gap" | "process_epoch_changed")[];
  readonly "parser_flags": readonly ("invalid_utf8" | "malformed_json" | "incomplete_tail" | "parser_limit")[];
  readonly "live_events_dropped": HistoryPageDefsNullableCounter;
}

export interface HistoryPageRuntimeObservationDtoTiming {
  readonly "clock_domain_id": Uuid | null;
  readonly "duration_ms": HistoryPageDefsNullableCounter;
  readonly "first_observed_at": HistoryPageDefsNullableUtc;
  readonly "last_observed_at": HistoryPageDefsNullableUtc;
  readonly "provider_first_at"?: HistoryPageDefsNullableUtc;
  readonly "provider_last_at"?: HistoryPageDefsNullableUtc;
}

export interface HistoryPageRuntimeObservationDtoTools {
  readonly "coverage": "complete" | "partial" | "unavailable";
  readonly "observed_calls": HistoryPageDefsNullableCounter;
}

export interface HookDeliveriesView {
  readonly "items": readonly (HookDeliveryView)[];
  readonly "next_cursor": string | null;
  readonly "has_more": boolean;
}

export interface HookDeliveryView {
  readonly "delivery_id": Uuid;
  readonly "subscription_id": string;
  readonly "event_id": Uuid;
  readonly "event_type": string;
  readonly "state": "pending" | "delivered" | "dead";
  readonly "attempts": number;
  readonly "available_at": IsoDateTime;
  readonly "last_error": string | null;
}

export interface HookPolicyView {
  readonly "hook_modes": { readonly [key: string]: "off" | "warn" | "strict" };
  readonly "permissions": { readonly [key: string]: HookPolicyViewDefsJsonValue };
  readonly "reserved_paths": readonly (string)[];
  readonly "managed_file_paths": readonly (string)[];
  readonly "changelog": HookPolicyViewChangelog;
  readonly "subscriptions": readonly (HookPolicyViewDefsHostSubscriptionView)[];
  readonly "generation": number;
  readonly "ttl_seconds": number;
  readonly "capabilities"?: readonly ("secrets" | "docker_socket" | "external_services")[];
}

export interface HookPolicyViewChangelog {
  readonly "code_globs": readonly (string)[];
  readonly "changelog_path": string;
  readonly "skip_marker": string;
  readonly "changelog_paths"?: readonly (string)[];
}

export interface HookPolicyViewDefsBackoff {
  readonly "initial_ms": number;
  readonly "factor": number;
  readonly "max_ms": number;
}

export interface HookPolicyViewDefsHostSubscriptionView {
  readonly "id": string;
  readonly "class": "enforcement" | "workflow" | "observation";
  readonly "event_types": readonly (string)[];
  readonly "argv": readonly (string)[];
  readonly "cwd": "checkout" | "state_dir";
  readonly "env_allow": readonly (string)[];
  readonly "env_refs": { readonly [key: string]: string };
  readonly "timeout_ms": number;
  readonly "retry": HookPolicyViewDefsRetrySpec;
  readonly "failure_policy": "deny" | "warn" | "retry";
  readonly "digest": string;
}

export type HookPolicyViewDefsJsonValue = string | number | boolean | null | readonly (HookPolicyViewDefsJsonValue)[] | { readonly [key: string]: HookPolicyViewDefsJsonValue };

export interface HookPolicyViewDefsRetrySpec {
  readonly "max_attempts": number;
  readonly "backoff": HookPolicyViewDefsBackoff;
}

export interface HookSubscriptionView {
  readonly "id": string;
  readonly "class": "enforcement" | "workflow" | "observation";
  readonly "kind": "webhook" | "command" | "event_sink";
  readonly "execution_location": "control_plane" | "host";
  readonly "event_types": readonly (string)[];
  readonly "target_summary": string;
  readonly "enabled": boolean;
  readonly "valid": boolean;
  readonly "violations": readonly ({ readonly [key: string]: HookSubscriptionViewDefsJsonValue })[];
  readonly "defined_at": string;
  readonly "digest": string;
}

export type HookSubscriptionViewDefsJsonValue = string | number | boolean | null | readonly (HookSubscriptionViewDefsJsonValue)[] | { readonly [key: string]: HookSubscriptionViewDefsJsonValue };

export type HostArch = (typeof HostArchValues)[number];

export const HostArchValues = ["x86_64", "arm64", "other"] as const;

export type HostOs = (typeof HostOsValues)[number];

export const HostOsValues = ["linux", "macos", "windows"] as const;

export interface ImportGraph {
  readonly "project_id": Uuid | null;
  readonly "source": string;
  readonly "repository_id": Uuid | null;
  readonly "index": ImportGraphIndex;
  readonly "nodes": readonly (ImportGraphNodesItem)[];
  readonly "edges": readonly (ImportGraphEdgesItem)[];
  readonly "workspace_id"?: Uuid;
  readonly "replace"?: boolean;
}

export type ImportGraphDefsJsonValue = string | number | boolean | null | readonly (ImportGraphDefsJsonValue)[] | { readonly [key: string]: ImportGraphDefsJsonValue };

export interface ImportGraphDefsLimitation {
  readonly "code": "depth_limit" | "node_limit" | "language_unsupported" | "dynamic_dispatch" | "generated_excluded" | "parse_errors" | "index_stale" | "index_old" | "index_dirty" | "no_index" | "cross_repository_unresolved";
  readonly "message": string;
  readonly "count": number | null;
}

export interface ImportGraphEdgesItem {
  readonly "src_key": string;
  readonly "dst_key": string;
  readonly "type": "uses" | "knows" | "relates_to" | "belongs_to" | "depends_on" | "provided_by" | "requires" | "references";
  readonly "attrs": { readonly [key: string]: ImportGraphDefsJsonValue };
  readonly "source_key": string;
  readonly "basis"?: "declared" | "lsp" | "ast" | "text" | "heuristic";
}

export interface ImportGraphIndex {
  readonly "dirty": boolean;
  readonly "languages": readonly (string)[];
  readonly "basis_default": "declared" | "lsp" | "ast" | "text" | "heuristic";
  readonly "tool_name": string;
  readonly "tool_version": string;
  readonly "indexed_at": IsoDateTime;
  readonly "completeness": "complete" | "partial";
  readonly "limitations": readonly (ImportGraphDefsLimitation)[];
  readonly "files_indexed": number;
  readonly "files_skipped": number;
  readonly "revision"?: string | null;
}

export interface ImportGraphNodesItem {
  readonly "node_key": string;
  readonly "type": "project" | "agent" | "memory" | "skill" | "entity" | "tool" | "package" | "doc" | "symbol";
  readonly "attrs": { readonly [key: string]: ImportGraphDefsJsonValue };
}

export interface ImportGraphResult {
  readonly "index_id": Uuid;
  readonly "generation": number;
  readonly "nodes_upserted": number;
  readonly "nodes_removed": number;
  readonly "edges_added": number;
  readonly "edges_removed": number;
  readonly "edges_rejected": readonly ({ readonly [key: string]: ImportGraphResultDefsJsonValue })[];
}

export type ImportGraphResultDefsJsonValue = string | number | boolean | null | readonly (ImportGraphResultDefsJsonValue)[] | { readonly [key: string]: ImportGraphResultDefsJsonValue };

export interface InstallPack {
  readonly "payload": PackPayload;
  readonly "origin_label": string;
  readonly "trust"?: "operator" | "third_party";
  readonly "allow_quarantine"?: boolean;
  readonly "dry_run"?: boolean;
}

export type IsoDateTime = string;

export interface KeySpecDoc {
  readonly "chain": "work" | "host";
  readonly "levels": readonly ("instance" | "workspace" | "project" | "plan" | "run" | "host")[];
  readonly "merge": "replace" | "deep_merge" | "append" | "append_unique" | "union" | "narrow";
  readonly "reload": "live" | "run_frozen" | "restart";
  readonly "override": boolean;
  readonly "sensitivity": "public" | "internal" | "secret";
  readonly "portable": boolean;
  readonly "lockable": boolean;
  readonly "nullable": boolean;
  readonly "pack": boolean;
  readonly "confirm": boolean;
  readonly "ui": KeySpecDocUi;
  readonly "path"?: boolean;
  readonly "write_permission"?: string;
  readonly "validators"?: readonly (string)[];
  readonly "narrow"?: KeySpecDocNarrow;
  readonly "deprecated"?: KeySpecDocDeprecated;
}

export interface KeySpecDocDeprecated {
  readonly "since": string;
  readonly "replacement"?: string;
  readonly "until"?: string;
}

export interface KeySpecDocNarrow {
  readonly "direction"?: "min" | "max" | "and" | "or" | "intersect";
  readonly "order"?: readonly (string)[];
  readonly "unlimited"?: unknown;
}

export interface KeySpecDocUi {
  readonly "group": string;
  readonly "order": number;
  readonly "widget": "toggle" | "number" | "select" | "text" | "textarea" | "path" | "tags" | "map" | "json" | "secret";
  readonly "advanced"?: boolean;
  readonly "title"?: string;
  readonly "help_url"?: string;
}

export interface LeaseExpired {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "assignment_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "worker_id": Uuid;
  readonly "fencing_token": LeaseExpiredDefsJsonValue;
  readonly "cause"?: LeaseExpiredDefsCause;
}

export interface LeaseExpiredDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (LeaseExpiredDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface LeaseExpiredDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type LeaseExpiredDefsJsonValue = string | number | boolean | null | readonly (LeaseExpiredDefsJsonValue)[] | { readonly [key: string]: LeaseExpiredDefsJsonValue };

export type LessonView = LessonViewDefsLessonView;

export interface LessonViewDefsEvidenceRef {
  readonly "kind": string;
  readonly "id": string;
}

export interface LessonViewDefsLessonApplicability {
  readonly "applies_to"?: string | null;
  readonly "validated_versions"?: readonly (readonly [string, string])[];
  readonly "review_after"?: IsoDateTime | null;
}

export interface LessonViewDefsLessonView {
  readonly "id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "scope_id": Uuid;
  readonly "kind": "heuristic" | "procedure" | "gotcha";
  readonly "trigger": string;
  readonly "action": string;
  readonly "evidence": readonly (LessonViewDefsEvidenceRef)[];
  readonly "confidence": number;
  readonly "confidence_tier": "none" | "tentative" | "moderate" | "strong" | "core";
  readonly "state": "curated" | "deprecated";
  readonly "candidate_id": Uuid;
  readonly "promoted_by": Uuid;
  readonly "promoted_at": IsoDateTime;
  readonly "deprecated_by": Uuid | null;
  readonly "deprecated_at": IsoDateTime | null;
  readonly "deprecation_reason": string | null;
  readonly "supersedes_id": Uuid | null;
  readonly "review_flag": "none" | "decay";
  readonly "applicability": LessonViewDefsLessonApplicability;
  readonly "row_version": number;
}

export interface LessonsView {
  readonly "items": readonly (LessonsViewDefsLessonView)[];
  readonly "next_cursor": string | null;
  readonly "has_more": boolean;
}

export interface LessonsViewDefsEvidenceRef {
  readonly "kind": string;
  readonly "id": string;
}

export interface LessonsViewDefsLessonApplicability {
  readonly "applies_to"?: string | null;
  readonly "validated_versions"?: readonly (readonly [string, string])[];
  readonly "review_after"?: IsoDateTime | null;
}

export interface LessonsViewDefsLessonView {
  readonly "id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "scope_id": Uuid;
  readonly "kind": "heuristic" | "procedure" | "gotcha";
  readonly "trigger": string;
  readonly "action": string;
  readonly "evidence": readonly (LessonsViewDefsEvidenceRef)[];
  readonly "confidence": number;
  readonly "confidence_tier": "none" | "tentative" | "moderate" | "strong" | "core";
  readonly "state": "curated" | "deprecated";
  readonly "candidate_id": Uuid;
  readonly "promoted_by": Uuid;
  readonly "promoted_at": IsoDateTime;
  readonly "deprecated_by": Uuid | null;
  readonly "deprecated_at": IsoDateTime | null;
  readonly "deprecation_reason": string | null;
  readonly "supersedes_id": Uuid | null;
  readonly "review_flag": "none" | "decay";
  readonly "applicability": LessonsViewDefsLessonApplicability;
  readonly "row_version": number;
}

export interface ListCandidates {
  readonly "workspace_id": Uuid;
  readonly "project_id"?: Uuid;
  readonly "states"?: readonly ("observed" | "candidate" | "promoted" | "rejected" | "deprecated")[];
  readonly "detector"?: "resolved_failure" | "workaround" | "pathology" | "workflow_relaunch";
  readonly "min_tier"?: "none" | "tentative" | "moderate" | "strong" | "core";
  readonly "after"?: string | null;
  readonly "limit"?: number;
}

export interface ListDeadOutboxResult {
  readonly "items": readonly (ListDeadOutboxResultItemsItem)[];
  readonly "next": string | null;
}

export interface ListDeadOutboxResultItemsItem {
  readonly "outbox_id": Uuid;
  readonly "event_id": Uuid;
  readonly "destination": string;
  readonly "attempts": number;
  readonly "last_error": string | null;
  readonly "created_at": IsoDateTime;
}

export interface ListGraphIndexes {
  readonly "workspace_id": Uuid;
  readonly "repository_id"?: Uuid;
  readonly "source"?: string;
}

export interface ListHookSubscriptionsResult {
  readonly "items": readonly (HookSubscriptionView)[];
}

export interface ListLessons {
  readonly "workspace_id": Uuid;
  readonly "project_id"?: Uuid;
  readonly "state"?: "curated" | "deprecated";
  readonly "kind"?: "heuristic" | "procedure" | "gotcha";
  readonly "after"?: string | null;
  readonly "limit"?: number;
}

export interface ListMemory {
  readonly "project_id": Uuid;
  readonly "scope"?: ListMemoryScope;
  readonly "include_expired"?: boolean;
  readonly "after"?: string | null;
  readonly "limit"?: number;
}

export interface ListMemoryScope {
  readonly "kind": "project" | "namespace" | "global";
  readonly "namespace"?: string;
}

export type ListProfiles = Record<string, never>;

export interface ListRuntimesResult {
  readonly "items": RuntimesView;
}

export interface ListSignals {
  readonly "workspace_id": Uuid;
  readonly "candidate_id": Uuid;
  readonly "after"?: string | null;
  readonly "limit"?: number;
}

export interface ManualVerdictRecorded {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "check_execution_id": Uuid;
  readonly "check_key": ManualVerdictRecordedDefsJsonValue;
  readonly "verdict": ManualVerdictRecordedDefsJsonValue;
  readonly "by": ManualVerdictRecordedDefsJsonValue;
  readonly "cause"?: ManualVerdictRecordedDefsCause;
}

export interface ManualVerdictRecordedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (ManualVerdictRecordedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface ManualVerdictRecordedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type ManualVerdictRecordedDefsJsonValue = string | number | boolean | null | readonly (ManualVerdictRecordedDefsJsonValue)[] | { readonly [key: string]: ManualVerdictRecordedDefsJsonValue };

export interface MembershipView {
  readonly "scope_id": Uuid;
  readonly "scope_kind": "instance" | "workspace" | "project" | "plan" | "run" | "host";
  readonly "principal_id": Uuid;
  readonly "display_name": string;
  readonly "role": Role;
  readonly "granted_at": IsoDateTime;
}

export interface MemorySearchView {
  readonly "items": readonly (MemorySearchViewDefsMemoryEntryView)[];
  readonly "truncated": boolean;
}

export interface MemorySearchViewDefsMemoryEntryView {
  readonly "id": Uuid;
  readonly "scope": MemorySearchViewDefsMemoryScope;
  readonly "kind": "context" | "fact" | "blocker" | "coordination" | "active_handoff" | "health_probe";
  readonly "body": string;
  readonly "created_at": IsoDateTime;
  readonly "expires_at": IsoDateTime;
  readonly "created_by": Uuid;
  readonly "writer": string;
  readonly "source": "cli" | "mcp" | "hook" | "api" | "internal";
  readonly "state": "live" | "forgotten" | "expired" | "superseded";
  readonly "state_changed_at": IsoDateTime | null;
  readonly "supersedes_id": Uuid | null;
  readonly "row_version": number;
}

export interface MemorySearchViewDefsMemoryScope {
  readonly "kind": "project" | "namespace" | "global";
  readonly "scope_id": Uuid | null;
  readonly "namespace": string | null;
  readonly "workspace_id": Uuid | null;
}

export interface MemoryView {
  readonly "items": readonly (MemoryViewDefsMemoryEntryView)[];
  readonly "next_cursor": string | null;
  readonly "has_more": boolean;
}

export interface MemoryViewDefsMemoryEntryView {
  readonly "id": Uuid;
  readonly "scope": MemoryViewDefsMemoryScope;
  readonly "kind": "context" | "fact" | "blocker" | "coordination" | "active_handoff" | "health_probe";
  readonly "body": string;
  readonly "created_at": IsoDateTime;
  readonly "expires_at": IsoDateTime;
  readonly "created_by": Uuid;
  readonly "writer": string;
  readonly "source": "cli" | "mcp" | "hook" | "api" | "internal";
  readonly "state": "live" | "forgotten" | "expired" | "superseded";
  readonly "state_changed_at": IsoDateTime | null;
  readonly "supersedes_id": Uuid | null;
  readonly "row_version": number;
}

export interface MemoryViewDefsMemoryScope {
  readonly "kind": "project" | "namespace" | "global";
  readonly "scope_id": Uuid | null;
  readonly "namespace": string | null;
  readonly "workspace_id": Uuid | null;
}

export interface MigrationStatusResult {
  readonly "known_version": number;
  readonly "db_version": number;
  readonly "state": "ok" | "not_migrated" | "too_new";
  readonly "migrations": readonly (MigrationStatusResultMigrationsItem)[];
}

export interface MigrationStatusResultMigrationsItem {
  readonly "version": number;
  readonly "name": string;
  readonly "state": "applied" | "pending" | "modified" | "unknown";
  readonly "applied_at"?: IsoDateTime;
}

export interface ModelsView {
  readonly "catalog_version": string;
  readonly "catalog_digest": string;
  readonly "stale": boolean;
  readonly "models": readonly ({ readonly [key: string]: unknown })[];
}

export interface OutputSealed {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "task_id": Uuid;
  readonly "output_id": Uuid;
  readonly "seq": OutputSealedDefsJsonValue;
  readonly "source": OutputSealedDefsJsonValue;
  readonly "manifest_digest": string;
  readonly "tree_digest": string;
  readonly "files_changed": OutputSealedDefsJsonValue;
  readonly "outside_write_scope_count": OutputSealedDefsJsonValue;
  readonly "excluded_count": OutputSealedDefsJsonValue;
  readonly "cause": OutputSealedDefsJsonValue;
  readonly "produced_by_step_id"?: Uuid | null;
}

export type OutputSealedDefsJsonValue = string | number | boolean | null | readonly (OutputSealedDefsJsonValue)[] | { readonly [key: string]: OutputSealedDefsJsonValue };

export interface PackManifest {
  readonly "schema": "urn:planner:extensions:pack:v1";
  readonly "slug": string;
  readonly "version": string;
  readonly "title": string;
  readonly "description": string;
  readonly "publisher": string;
  readonly "trust": PackTrust;
  readonly "license": string;
  readonly "requires_planner": string;
  readonly "priority"?: number;
  readonly "config"?: Readonly<Record<string, unknown>>;
  readonly "exclusive_groups"?: readonly (PackManifestDocExclusiveGroupsItem)[];
  readonly "overrides"?: readonly (PackManifestDocOverridesItem)[];
}

export interface PackManifestDocExclusiveGroupsItem {
  readonly "name": string;
  readonly "max": number;
  readonly "description": string;
}

export interface PackManifestDocOverridesItem {
  readonly "kind": ResourceKind;
  readonly "key": string;
  readonly "reason": string;
}

export interface PackPayload {
  readonly "manifest_text": string;
  readonly "files": readonly (PackPayloadFilesItem)[];
}

export interface PackPayloadFilesItem {
  readonly "path": string;
  readonly "content_b64": string;
}

export type PackTrust = (typeof PackTrustValues)[number];

export const PackTrustValues = ["builtin", "operator", "third_party"] as const;

export interface PackView {
  readonly "pack_id": Uuid;
  readonly "slug": string;
  readonly "title": string;
  readonly "trust": PackTrust;
  readonly "priority": number;
  readonly "versions": readonly (PackViewVersionsItem)[];
  readonly "manifest": PackManifest;
  readonly "resources_by_kind": { readonly [key: string]: number };
}

export interface PackViewVersionsItem {
  readonly "version_id": Uuid;
  readonly "version": string;
  readonly "state": "active" | "retired";
  readonly "installed_at": IsoDateTime;
}

export interface PacksView {
  readonly "items": readonly (PacksViewItemsItem)[];
  readonly "next_cursor": string | null;
}

export interface PacksViewItemsItem {
  readonly "pack_id": Uuid;
  readonly "slug": string;
  readonly "title": string;
  readonly "trust": PackTrust;
  readonly "priority": number;
  readonly "versions": readonly (PacksViewItemsItemVersionsItem)[];
}

export interface PacksViewItemsItemVersionsItem {
  readonly "version_id": Uuid;
  readonly "version": string;
  readonly "state": "active" | "retired";
  readonly "installed_at": IsoDateTime;
}

export interface PathologyStats {
  readonly "project_id": Uuid;
  readonly "window"?: number;
}

export interface PathologyStatsView {
  readonly "window": number;
  readonly "records": number;
  readonly "codes": readonly (PathologyStatsViewCodesItem)[];
}

export interface PathologyStatsViewCodesItem {
  readonly "code": "file_reread" | "tool_error_loop" | "no_op_run" | "no_verify" | "cache_miss" | "retrieval_stuffing" | "protected_write" | "static_context" | "fanout";
  readonly "count": number;
  readonly "severity_max": "info" | "attention";
}

export interface PauseAutopilot {
  readonly "project_id": Uuid;
  readonly "reason": string;
  readonly "stop_after"?: Uuid;
}

export interface PermissionLayer {
  readonly "allowed_isolation"?: readonly (PermissionLayerDocDefsIsolationProfile)[];
  readonly "fs"?: PermissionLayerDocFs;
  readonly "commands"?: PermissionLayerDocDefsCommandPolicy;
  readonly "network"?: PermissionLayerDocDefsNetworkPolicy;
  readonly "tools"?: PermissionLayerDocTools;
  readonly "effects"?: PermissionLayerDocEffects;
  readonly "operations"?: PermissionLayerDocOperations;
  readonly "source"?: string;
}

export interface PermissionLayerDocDefsCommandPolicy {
  readonly "mode"?: "none" | "allowlist" | "denylist";
  readonly "programs"?: readonly (string)[];
  readonly "subcommands"?: { readonly [key: string]: readonly (string)[] };
  readonly "deny_patterns"?: readonly (string)[];
  readonly "ask_patterns"?: readonly (string)[];
  readonly "inline_interpreters"?: readonly (string)[];
  readonly "trust_inline_interpreters"?: boolean;
}

export type PermissionLayerDocDefsIsolationProfile = "none" | "worktree" | "landlock" | "container" | string;

export interface PermissionLayerDocDefsNetworkPolicy {
  readonly "mode"?: "none" | "allowlist" | "any";
  readonly "hosts"?: readonly (string)[];
}

export interface PermissionLayerDocDefsOperationRule {
  readonly "decision": "allow" | "warn" | "ask" | "task_authority" | "capability" | "intent" | "deny";
  readonly "capability"?: "secrets" | "docker_socket" | "external_services";
  readonly "risk"?: "low" | "medium" | "high" | "critical";
}

export interface PermissionLayerDocDefsPathPolicy {
  readonly "allow"?: readonly (PermissionLayerDocDefsPathRule)[];
  readonly "deny"?: readonly (PermissionLayerDocDefsPathRule)[];
}

export interface PermissionLayerDocDefsPathRule {
  readonly "scope": "worktree" | "materials" | "tmp" | "home" | "safe_dir" | "any";
  readonly "pattern": string;
  readonly "mount"?: string;
}

export interface PermissionLayerDocEffects {
  readonly "allow"?: readonly ("git_commit" | "git_push" | "pr_create" | "message" | "publish" | "fs_write_external")[];
  readonly "need_approval"?: readonly ("git_commit" | "git_push" | "pr_create" | "message" | "publish" | "fs_write_external")[];
}

export interface PermissionLayerDocFs {
  readonly "read"?: PermissionLayerDocDefsPathPolicy;
  readonly "write"?: PermissionLayerDocDefsPathPolicy;
}

export interface PermissionLayerDocOperations {
  readonly "modify_write_set"?: PermissionLayerDocDefsOperationRule;
  readonly "modify_outside_write_set"?: PermissionLayerDocDefsOperationRule;
  readonly "delete_tracked"?: PermissionLayerDocDefsOperationRule;
  readonly "delete_own_untracked"?: PermissionLayerDocDefsOperationRule;
  readonly "delete_foreign_untracked"?: PermissionLayerDocDefsOperationRule;
  readonly "modify_git_dir"?: PermissionLayerDocDefsOperationRule;
  readonly "git_discard"?: PermissionLayerDocDefsOperationRule;
  readonly "git_push"?: PermissionLayerDocDefsOperationRule;
  readonly "git_force_push"?: PermissionLayerDocDefsOperationRule;
  readonly "forge_write"?: PermissionLayerDocDefsOperationRule;
  readonly "release_publish"?: PermissionLayerDocDefsOperationRule;
  readonly "secrets_access"?: PermissionLayerDocDefsOperationRule;
  readonly "docker_socket"?: PermissionLayerDocDefsOperationRule;
  readonly "external_services"?: PermissionLayerDocDefsOperationRule;
}

export interface PermissionLayerDocTools {
  readonly "allow"?: readonly (string)[];
}

export interface PlanSummaryView {
  readonly "plan_id": Uuid;
  readonly "alias": string;
  readonly "title": string;
  readonly "purpose": "standard" | "review_requests";
  readonly "lifecycle_state": "active" | "archived";
  readonly "current_revision_id": Uuid | null;
  readonly "current_revision_no": number | null;
  readonly "open_drafts": number;
  readonly "updated_at": IsoDateTime;
}

export interface PolicyProfile {
  readonly "schema": "urn:planner:policy:profile:v1";
  readonly "id": string;
  readonly "version": string;
  readonly "description": string;
  readonly "requires_host_flag": boolean;
  readonly "allowed_isolation": readonly (PolicyProfileDocDefsIsolationProfile)[];
  readonly "fs": PolicyProfileDocFs;
  readonly "commands": PolicyProfileDocDefsCommandPolicy;
  readonly "network": PolicyProfileDocDefsNetworkPolicy;
  readonly "tools": PolicyProfileDocTools;
  readonly "effects": PolicyProfileDocEffects;
  readonly "operations": PolicyProfileDocOperations;
}

export interface PolicyProfileDocDefsCommandPolicy {
  readonly "mode": "none" | "allowlist" | "denylist";
  readonly "programs": readonly (string)[];
  readonly "subcommands": { readonly [key: string]: readonly (string)[] };
  readonly "deny_patterns": readonly (string)[];
  readonly "ask_patterns": readonly (string)[];
  readonly "inline_interpreters": readonly (string)[];
  readonly "trust_inline_interpreters": boolean;
}

export type PolicyProfileDocDefsIsolationProfile = "none" | "worktree" | "landlock" | "container" | string;

export interface PolicyProfileDocDefsNetworkPolicy {
  readonly "mode": "none" | "allowlist" | "any";
  readonly "hosts": readonly (string)[];
}

export interface PolicyProfileDocDefsOperationRule {
  readonly "decision": "allow" | "warn" | "ask" | "task_authority" | "capability" | "intent" | "deny";
  readonly "capability"?: "secrets" | "docker_socket" | "external_services";
  readonly "risk"?: "low" | "medium" | "high" | "critical";
}

export interface PolicyProfileDocDefsPathPolicy {
  readonly "allow": readonly (PolicyProfileDocDefsPathRule)[];
  readonly "deny": readonly (PolicyProfileDocDefsPathRule)[];
}

export interface PolicyProfileDocDefsPathRule {
  readonly "scope": "worktree" | "materials" | "tmp" | "home" | "safe_dir" | "any";
  readonly "pattern": string;
  readonly "mount"?: string;
}

export interface PolicyProfileDocEffects {
  readonly "allow": readonly ("git_commit" | "git_push" | "pr_create" | "message" | "publish" | "fs_write_external")[];
  readonly "need_approval": readonly ("git_commit" | "git_push" | "pr_create" | "message" | "publish" | "fs_write_external")[];
}

export interface PolicyProfileDocFs {
  readonly "read": PolicyProfileDocDefsPathPolicy;
  readonly "write": PolicyProfileDocDefsPathPolicy;
}

export interface PolicyProfileDocOperations {
  readonly "modify_write_set": PolicyProfileDocDefsOperationRule;
  readonly "modify_outside_write_set": PolicyProfileDocDefsOperationRule;
  readonly "delete_tracked": PolicyProfileDocDefsOperationRule;
  readonly "delete_own_untracked": PolicyProfileDocDefsOperationRule;
  readonly "delete_foreign_untracked": PolicyProfileDocDefsOperationRule;
  readonly "modify_git_dir": PolicyProfileDocDefsOperationRule;
  readonly "git_discard": PolicyProfileDocDefsOperationRule;
  readonly "git_push": PolicyProfileDocDefsOperationRule;
  readonly "git_force_push": PolicyProfileDocDefsOperationRule;
  readonly "forge_write": PolicyProfileDocDefsOperationRule;
  readonly "release_publish": PolicyProfileDocDefsOperationRule;
  readonly "secrets_access": PolicyProfileDocDefsOperationRule;
  readonly "docker_socket": PolicyProfileDocDefsOperationRule;
  readonly "external_services": PolicyProfileDocDefsOperationRule;
}

export interface PolicyProfileDocTools {
  readonly "allow": readonly (string)[];
}

export type PrincipalKind = (typeof PrincipalKindValues)[number];

export const PrincipalKindValues = ["human", "service", "worker"] as const;

export interface PrincipalView {
  readonly "principal_id": Uuid;
  readonly "kind": PrincipalKind;
  readonly "display_name": string;
  readonly "state": "active" | "disabled";
  readonly "created_at": IsoDateTime;
  readonly "row_version": number;
  readonly "identities": readonly (PrincipalViewIdentitiesItem)[];
}

export interface PrincipalViewIdentitiesItem {
  readonly "issuer": string;
  readonly "subject": string;
}

export interface Problem {
  readonly "type": string;
  readonly "title": string;
  readonly "status": number;
  readonly "code": "NOT_FOUND" | "AMBIGUOUS_REFERENCE" | "SCHEMA_INVALID" | "INVALID_REFERENCE" | "UNAUTHENTICATED" | "FORBIDDEN" | "VERSION_CONFLICT" | "IDEMPOTENCY_KEY_REUSED" | "ALREADY_EXISTS" | "ID_CONFLICT" | "MODULE_DISABLED" | "CONFIG_UNKNOWN_KEY" | "CONFIG_SCOPE_NOT_ALLOWED" | "CONFIG_INVALID" | "CONFIG_LOCKED" | "CONFIG_NARROWING_VIOLATION" | "CONFIG_REGISTRY_INVALID" | "BOOTSTRAP_MISSING" | "SCHEMA_TOO_NEW" | "MIGRATION_CHECKSUM_MISMATCH" | "PROJECT_ARCHIVED" | "CHECKOUT_UNBOUND" | "CHECKOUT_MISMATCH" | "REPOSITORY_UNSAFE" | "BLOB_DIGEST_MISMATCH" | "FILE_TRASHED" | "FILE_VERSION_NOT_READY" | "EXTENSION_WIDENS_PERMISSIONS" | "EXTENSION_DIGEST_CONFLICT" | "RESOURCE_QUARANTINED" | "DEPENDENCY_CYCLE" | "PLAN_NOT_READY" | "PLAN_ARCHIVED" | "DRAFT_NOT_OPEN" | "BASE_REVISION_CHANGED" | "NO_CHANGES" | "READINESS_REQUIRED" | "RUN_NOT_ACTIVE" | "INVALID_TRANSITION" | "LEASE_LOST" | "NOTHING_TO_CLAIM" | "MANUAL_PENDING" | "APPROVAL_REQUIRED" | "WAITING_FOR_ANSWER" | "APPROVAL_MISMATCH" | "BUDGET_EXHAUSTED" | "REWORK_LIMIT_REACHED" | "NOT_ACCEPTABLE" | "WRITE_SCOPE_VIOLATION" | "RESULT_INVALID" | "REPAIR_SEMANTIC_DRIFT" | "CONTEXT_OVER_BUDGET" | "CAPABILITY_UNAVAILABLE" | "SANDBOX_UNAVAILABLE" | "RUNTIME_NOT_INSTALLED" | "RUNTIME_AUTH_EXPIRED" | "RATE_LIMITED" | "QUOTA_EXHAUSTED" | "RUNTIME_CRASHED" | "RUNTIME_TIMEOUT" | "CANCEL_IGNORED" | "INTEGRATION_CONFLICT" | "INTEGRATION_RECHECK_FAILED" | "INTEGRATION_HOST_MISMATCH" | "OUTCOME_UNKNOWN" | "PROJECTION_CONFLICT" | "HOOK_BACKEND_UNAVAILABLE" | "MEMORY_LIMIT_REACHED" | "BACKEND_UNAVAILABLE" | "SERIALIZATION_FAILURE" | "INTERNAL_ERROR" | "SCHEMA_NOT_MIGRATED" | "CLIENT_TOO_OLD" | "SECRET_UNAVAILABLE" | "SECRET_PERMISSIONS" | "HOST_REJECTED" | "ORIGIN_REJECTED" | "PAYLOAD_TOO_LARGE" | "UNSUPPORTED_MEDIA_TYPE" | "LENGTH_REQUIRED" | "PRECONDITION_REQUIRED" | "TOO_MANY_STREAMS" | "INSTANCE_UNKNOWN" | "NO_PROJECT_SCOPE" | "CONFIG_OP_NOT_ALLOWED" | "CONFIRMATION_REQUIRED" | "LAST_OWNER_REQUIRED" | "CONTENT_UNSAFE" | "BLOB_TOO_LARGE" | "STAGED_BLOB_CONSUMED" | "STAGED_BLOB_EXPIRED" | "EXTENSION_OVERRIDE_NOT_DECLARED" | "EXTENSION_INCOMPATIBLE" | "EXTENSION_PROFILE_ROLE_MISMATCH" | "FIELD_OWNED" | "REBASE_CONFLICTS" | "CONTEXT_INPUT_MISSING" | "CONTEXT_MANIFEST_TAMPERED" | "CONTEXT_CONFLICT" | "CONTEXT_MATERIAL_UNAVAILABLE" | "CONTEXT_TEMPLATE_INVALID" | "CONTEXT_NOT_FINALIZED" | "RESEARCH_SOURCE_UNAVAILABLE" | "RESEARCH_SOURCE_TIMEOUT" | "RESEARCH_SOURCE_INVALID" | "RUNTIME_FORBIDDEN" | "RUNTIME_INVALID_REQUEST" | "MODEL_UNAVAILABLE" | "CONTENT_REFUSED" | "RUNTIME_TRANSPORT" | "RUNTIME_STREAM_INCOMPLETE" | "RUNTIME_OVERLOADED" | "CONTEXT_OVERFLOW" | "RUNTIME_FAILURE_UNCLASSIFIED" | "SESSION_CANCELLED" | "ROUTE_UNDERSHOOT" | "ADMISSION_REFUSED" | "CHECKS_MUTATED" | "DISK_LOW" | "SLOT_BUSY" | "NO_TASKS" | "EMERGENCY_STOPPED" | "AUTOPILOT_NOT_ENABLED" | "RECOVERY_CIRCUIT_OPEN" | "RUNTIME_ARTIFACT_IN_COMMIT" | "DECISION_REQUIRED" | "INTEGRATION_BRANCH_BUSY" | "CHECKOUT_BUSY" | "CHECK_TIMEOUT" | "CHECK_COMMAND_NOT_FOUND" | "CHECK_KILLED" | "CHECK_MISCONFIGURED" | "INTEGRATION_UNSAFE_TARGET" | "INTEGRATION_BOUNDARY_INVALID" | "INTEGRATION_PATH_COLLISION" | "INTEGRATION_DESIRED_TOO_LARGE" | "INTEGRATION_TRUSTED_REFUSED" | "HOOK_PAYLOAD_INVALID" | "HOOK_SUBSCRIPTION_LOCATION" | "MEMORY_SCOPE_REQUIRED" | "EXPORT_VAULT_NOT_FOUND" | "EXPORT_VAULT_MISSING" | "EXPORT_VAULT_PROJECT_UNKNOWN" | "EXPORT_NOTE_NO_FREE_NAME";
  readonly "category": "not_found" | "validation" | "conflict" | "precondition" | "forbidden" | "unauthenticated" | "capability" | "backend" | "outcome_unknown" | "internal";
  readonly "detail": string;
  readonly "details": Readonly<Record<string, unknown>>;
  readonly "retryable": boolean;
  readonly "request_id": string;
  readonly "instance": string;
}

export interface ProjectSummaryView {
  readonly "project_id": Uuid;
  readonly "slug": string;
  readonly "title": string;
  readonly "state": "active" | "archived";
}

export interface ProjectionSummaryView {
  readonly "projection_id": Uuid;
  readonly "checkout_binding_id": Uuid;
  readonly "host_id": Uuid;
  readonly "target": "claude_code" | "codex" | "antigravity" | "cursor" | "gemini_cli" | "grok";
  readonly "state": "pending" | "in_sync" | "drifted" | "failed" | "removed";
  readonly "desired_digest": string | null;
  readonly "applied_desired_digest": string | null;
  readonly "applied_at": IsoDateTime | null;
  readonly "drift_checked_at": IsoDateTime | null;
  readonly "row_version": number;
}

export interface ProjectionsView {
  readonly "items": readonly (ProjectionSummaryView)[];
  readonly "next_cursor": string | null;
  readonly "has_more": boolean;
}

export interface PromoteCandidate {
  readonly "workspace_id": Uuid;
  readonly "candidate_id": Uuid;
  readonly "expected_row_version": number;
  readonly "override_low_confidence"?: boolean;
  readonly "override_reason"?: string;
  readonly "resolve_conflict"?: "supersede" | "keep_both";
  readonly "supersedes_lesson_id"?: Uuid;
  readonly "applicability"?: PromoteCandidateDefsLessonApplicability;
}

export interface PromoteCandidateDefsLessonApplicability {
  readonly "applies_to"?: string | null;
  readonly "validated_versions"?: readonly (readonly [string, string])[];
  readonly "review_after"?: IsoDateTime | null;
}

export interface PromoteCandidateResult {
  readonly "lesson_id": Uuid;
}

export interface ReadinessReportView {
  readonly "report": { readonly [key: string]: ReadinessReportViewDefsJsonValue };
  readonly "effective_status": "ready" | "ready_with_advisories" | "not_ready" | "stale";
  readonly "stale_parts": readonly (string)[];
}

export type ReadinessReportViewDefsJsonValue = string | number | boolean | null | readonly (ReadinessReportViewDefsJsonValue)[] | { readonly [key: string]: ReadinessReportViewDefsJsonValue };

export interface ReadyPreviewViewDefsRoute {
  readonly "class": "economy" | "implementation" | "frontier";
  readonly "effort": "low" | "medium" | "high" | "xhigh" | "max";
  readonly "runtime"?: string;
  readonly "model"?: string;
  readonly "correction"?: ReadyPreviewViewDefsRouteCorrection;
}

export interface ReadyPreviewViewDefsRouteCorrection {
  readonly "class": "economy" | "implementation" | "frontier";
  readonly "effort": "low" | "medium" | "high" | "xhigh" | "max";
}

export interface RecomputeConfidence {
  readonly "workspace_id": Uuid;
  readonly "project_id"?: Uuid;
  readonly "batch"?: number;
}

export interface RecomputeConfidenceResult {
  readonly "recomputed": number;
  readonly "transitions": RecomputeConfidenceResultTransitions;
}

export interface RecomputeConfidenceResultTransitions {
  readonly "to_candidate": number;
  readonly "deprecated": number;
  readonly "curated_ready": number;
  readonly "lesson_decay": number;
}

export interface RecordActivity {
  readonly "project_id": Uuid;
  readonly "summary": RecordActivitySummary;
}

export interface RecordActivityResult {
  readonly "activity_record_id": Uuid | null;
  readonly "observations": number;
}

export interface RecordActivitySummary {
  readonly "schema": "urn:planner:learning:activity-summary:v1";
  readonly "source_kind": "attempt" | "client_session";
  readonly "source_key": string;
  readonly "outcome": "success" | "failure" | "unknown";
  readonly "observed_at": IsoDateTime;
  readonly "tools_total"?: number | null;
  readonly "reads_total"?: number | null;
  readonly "reads_unique"?: number | null;
  readonly "retrieval_calls"?: number | null;
  readonly "retrieval_result_chars"?: number | null;
  readonly "retrieval_repeated_queries"?: number | null;
  readonly "usage_input"?: number | null;
  readonly "usage_cache_read"?: number | null;
  readonly "usage_cache_write"?: number | null;
  readonly "protected_writes"?: readonly (string)[];
  readonly "workarounds"?: readonly (string)[];
  readonly "workflow_relaunches"?: readonly (RecordActivitySummaryWorkflowRelaunchesItem)[];
  readonly "top_rereads"?: readonly (RecordActivitySummaryTopRereadsItem)[];
  readonly "error_loops"?: readonly (RecordActivitySummaryErrorLoopsItem)[];
  readonly "files_changed"?: readonly (string)[];
  readonly "checks"?: readonly (RecordActivitySummaryChecksItem)[];
  readonly "cache_hit"?: number | null;
  readonly "agents"?: readonly (RecordActivitySummaryAgentsItem)[];
  readonly "context_window_tokens"?: number | null;
  readonly "adapter_id"?: string;
  readonly "adapter_version"?: string;
  readonly "parser_version"?: string;
  readonly "source_format"?: string;
  readonly "metric_coverage"?: { readonly [key: string]: "complete" | "partial" | "unknown" };
  readonly "task_outcome"?: "success" | "failure" | "unknown" | null;
  readonly "exposure_coverage"?: "complete" | "unknown";
  readonly "exposed_lesson_refs"?: readonly (RecordActivitySummaryExposedLessonRefsItem)[];
}

export interface RecordActivitySummaryAgentsItem {
  readonly "label": string;
  readonly "input_tokens": number | null;
  readonly "cache_read_tokens": number | null;
  readonly "messages": number | null;
}

export interface RecordActivitySummaryChecksItem {
  readonly "command": string | null;
  readonly "ok": boolean;
  readonly "origin": "agent_shell" | "check_execution";
  readonly "check_key"?: string | null;
}

export interface RecordActivitySummaryErrorLoopsItem {
  readonly "tool": string;
  readonly "length": number;
  readonly "snippet"?: string;
}

export interface RecordActivitySummaryExposedLessonRefsItem {
  readonly "id": Uuid;
  readonly "version": string;
  readonly "content_digest": string;
}

export interface RecordActivitySummaryTopRereadsItem {
  readonly "path": string;
  readonly "count": number;
}

export interface RecordActivitySummaryWorkflowRelaunchesItem {
  readonly "name": string;
  readonly "count": number;
  readonly "statuses": { readonly [key: string]: number };
}

export interface RecordManualVerdict {
  readonly "check_execution_id": Uuid;
  readonly "verdict": "pass" | "fail";
  readonly "comment": string;
  readonly "supersedes_verdict_id"?: Uuid;
}

export interface RecordManualVerdictResult {
  readonly "verdict_id": Uuid;
  readonly "task_status": string;
  readonly "next_action_kind": string;
}

export interface Remember {
  readonly "project_id": Uuid | null;
  readonly "kind": "context" | "fact" | "blocker" | "coordination" | "active_handoff" | "health_probe";
  readonly "body": string;
  readonly "ttl_hours": number | null;
  readonly "source": "cli" | "mcp" | "hook" | "api" | "internal";
  readonly "scope"?: RememberScope;
  readonly "expected_handoff_id"?: Uuid | null;
}

export interface RememberResult {
  readonly "entry_id": Uuid;
  readonly "expires_at": IsoDateTime;
  readonly "superseded_id": Uuid | null;
}

export interface RememberScope {
  readonly "kind": "project" | "namespace" | "global";
  readonly "namespace"?: string;
}

export interface RepairStorageSafeResult {
  readonly "repaired": readonly (RepairStorageSafeResultRepairedItem)[];
  readonly "skipped": readonly (RepairStorageSafeResultSkippedItem)[];
}

export interface RepairStorageSafeResultRepairedItem {
  readonly "code": string;
  readonly "target": RepairStorageSafeResultRepairedItemTarget;
  readonly "action": string;
}

export interface RepairStorageSafeResultRepairedItemTarget {
  readonly "kind": string;
  readonly "id": string;
  readonly "workspace_id"?: Uuid;
}

export interface RepairStorageSafeResultSkippedItem {
  readonly "code": string;
  readonly "target": RepairStorageSafeResultSkippedItemTarget;
  readonly "reason": string;
}

export interface RepairStorageSafeResultSkippedItemTarget {
  readonly "kind": string;
  readonly "id": string;
  readonly "workspace_id"?: Uuid;
}

export interface ReplaceTextChange {
  readonly "op": "replace_text";
  readonly "target": string;
  readonly "pointer": string;
  readonly "expected_text_digest": string;
  readonly "old_text": string;
  readonly "new_text": string;
}

export interface RepositoryView {
  readonly "repository_id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "title": string;
  readonly "canonical_remote": string | null;
  readonly "provider": "github" | "gitlab" | "bitbucket" | "gitea" | "other" | "none";
  readonly "external_id": string | null;
  readonly "row_version": number;
  readonly "created_at": IsoDateTime;
}

export interface ResearchResultView {
  readonly "result": { readonly [key: string]: ResearchResultViewDefsJsonValue };
}

export type ResearchResultViewDefsJsonValue = string | number | boolean | null | readonly (ResearchResultViewDefsJsonValue)[] | { readonly [key: string]: ResearchResultViewDefsJsonValue };

export interface ResolutionView {
  readonly "chosen": ResourceVersionView | null;
  readonly "candidates": readonly (ResolutionViewCandidatesItem)[];
  readonly "diagnostics": readonly ({ readonly [key: string]: unknown })[];
}

export interface ResolutionViewCandidatesItem {
  readonly "pack": string;
  readonly "version": string;
  readonly "digest": string;
  readonly "verdict": string;
  readonly "reason": string;
}

export type ResourceKind = (typeof ResourceKindValues)[number];

export const ResourceKindValues = ["skill", "steering", "agent_profile", "workflow", "plan_template", "prompt_block", "integration_bundle", "runtime_catalog", "model_guideline"] as const;

export interface ResourceVersionView {
  readonly "resource_version_id": Uuid;
  readonly "kind": ResourceKind;
  readonly "key": string;
  readonly "version": string;
  readonly "digest": string;
  readonly "pack_version_id": Uuid;
  readonly "manifest": { readonly [key: string]: unknown };
  readonly "files": readonly (ResourceVersionViewFilesItem)[];
  readonly "bodies"?: { readonly [key: string]: string };
}

export interface ResourceVersionViewFilesItem {
  readonly "path": string;
  readonly "size_bytes": number;
  readonly "digest": string;
}

export interface ResourcesView {
  readonly "items": readonly (ResourcesViewItemsItem)[];
  readonly "next_cursor": string | null;
}

export interface ResourcesViewItemsItem {
  readonly "kind": ResourceKind;
  readonly "key": string;
  readonly "version": string;
  readonly "digest": string;
  readonly "pack_slug": string;
  readonly "pack_version": string;
  readonly "verdict": "clean" | "quarantine";
  readonly "quarantined": boolean;
}

export interface RetryOutboxResult {
  readonly "requeued": number;
}

export interface ReviewCandidate {
  readonly "workspace_id": Uuid;
  readonly "candidate_id": Uuid;
  readonly "verdict": "approve" | "reject" | "edit" | "comment";
  readonly "expected_row_version": number;
  readonly "note"?: string;
  readonly "edited_trigger"?: string;
  readonly "edited_action"?: string;
  readonly "edited_kind"?: "heuristic" | "procedure" | "gotcha";
  readonly "proposal_id"?: Uuid;
}

export interface ReviewCandidateResult {
  readonly "review_id": Uuid;
  readonly "state": "observed" | "candidate" | "promoted" | "rejected" | "deprecated";
}

export interface ReviewCompleted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "review_id": Uuid;
  readonly "output_id": Uuid;
  readonly "round_no": ReviewCompletedDefsJsonValue;
  readonly "profile_key": ReviewCompletedDefsJsonValue;
  readonly "verdict": ReviewCompletedDefsJsonValue;
  readonly "finding_counts": ReviewCompletedDefsJsonValue;
  readonly "new_finding_keys": ReviewCompletedDefsJsonValue;
  readonly "evidence_refs": readonly (ReviewCompletedDefsJsonValue)[];
  readonly "cause": ReviewCompletedDefsJsonValue;
  readonly "reviewer_step_id"?: Uuid | null;
  readonly "base_output_id"?: Uuid | null;
}

export type ReviewCompletedDefsJsonValue = string | number | boolean | null | readonly (ReviewCompletedDefsJsonValue)[] | { readonly [key: string]: ReviewCompletedDefsJsonValue };

export interface ReviewReceipt {
  readonly "request_id": Uuid;
  readonly "run_id": Uuid;
  readonly "status": string;
  readonly "verdict": string | null;
  readonly "findings": readonly ({ readonly [key: string]: ReviewReceiptDefsJsonValue })[];
  readonly "output_id": Uuid;
  readonly "tree_digest": string;
  readonly "base_commit": string;
  readonly "head_commit": string;
}

export type ReviewReceiptDefsJsonValue = string | number | boolean | null | readonly (ReviewReceiptDefsJsonValue)[] | { readonly [key: string]: ReviewReceiptDefsJsonValue };

export interface ReviewRoiView {
  readonly "run_id": Uuid;
  readonly "completed_agent_reviews": number;
  readonly "completed_human_reviews": number;
  readonly "unique_findings": number;
  readonly "resolved_findings": number;
  readonly "rejected_findings": number;
  readonly "finished_reviewer_steps": number;
  readonly "priced_reviewer_steps": number;
  readonly "timed_reviewer_steps": number;
  readonly "observed_cost_usd": string | null;
  readonly "observed_duration_ms": number | null;
}

export interface RevisionVisaStatus {
  readonly "latest_signature": ApproveRevisionResult | null;
}

export type Role = (typeof RoleValues)[number];

export type RoleId = (typeof RoleIdValues)[number];

export const RoleIdValues = ["scout", "executor", "reviewer", "triager", "advisor", "researcher", "registrar"] as const;

export const RoleValues = ["owner", "maintainer", "member", "viewer", "worker"] as const;

export interface RouteExplainView {
  readonly "role": RoleId;
  readonly "scope": ScopeRefDto;
  readonly "admission": { readonly [key: string]: unknown };
  readonly "rejected": readonly ({ readonly [key: string]: unknown })[];
  readonly "config": { readonly [key: string]: unknown };
  readonly "host_id"?: Uuid;
  readonly "decision"?: { readonly [key: string]: unknown };
  readonly "error"?: RouteExplainViewError;
}

export interface RouteExplainViewError {
  readonly "code": string;
  readonly "message": string;
}

export interface RouteSnapshot {
  readonly "requested": RouteSnapshotRequested;
  readonly "resolved": RouteSnapshotResolved;
  readonly "route_source": "previous_route" | "plan_route" | "role_routing" | "role_fallback" | "preference" | "host_substitution";
  readonly "host_id": Uuid;
  readonly "executable_sha256": string | null;
  readonly "verification_key": string | null;
  readonly "effective_config_digest": string;
  readonly "reconfiguration_ids": readonly (Uuid)[];
  readonly "route_reason": "ROUTE_DEFAULT" | "ROUTE_FALLBACK" | "ROUTE_UPGRADED" | "ROUTE_OVERRIDE";
  readonly "runtime_version": string | null;
  readonly "adapter_version": string | null;
  readonly "catalog_digest": string | null;
  readonly "profile_version_id": Uuid | null;
  readonly "requested_route"?: RouteSnapshotRequestedRoute;
  readonly "selected_route"?: RouteSnapshotSelectedRoute;
}

export interface RouteSnapshotRequested {
  readonly "runtime_id": string | null;
  readonly "model": string | null;
  readonly "model_class": "economy" | "implementation" | "frontier" | null;
  readonly "effort": "low" | "medium" | "high" | "xhigh" | null;
}

export interface RouteSnapshotRequestedRoute {
  readonly "runtime_id": string;
  readonly "model": string;
  readonly "effort": "low" | "medium" | "high" | "xhigh";
}

export interface RouteSnapshotResolved {
  readonly "runtime_id": string;
  readonly "model": string;
  readonly "effort": "low" | "medium" | "high" | "xhigh" | null;
}

export interface RouteSnapshotSelectedRoute {
  readonly "runtime_id": string;
  readonly "model": string;
  readonly "effort": "low" | "medium" | "high" | "xhigh";
}

export interface RunBudgetView {
  readonly "accounts": readonly ({ readonly [key: string]: RunBudgetViewDefsJsonValue })[];
  readonly "unknown_usage_steps": number;
}

export type RunBudgetViewDefsJsonValue = string | number | boolean | null | readonly (RunBudgetViewDefsJsonValue)[] | { readonly [key: string]: RunBudgetViewDefsJsonValue };

export interface RunCancelled {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "reason": RunCancelledDefsJsonValue;
  readonly "by": RunCancelledDefsJsonValue;
  readonly "previous_stop_code"?: RunCancelledDefsJsonValue | null;
  readonly "cause"?: RunCancelledDefsCause;
}

export interface RunCancelledDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (RunCancelledDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface RunCancelledDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type RunCancelledDefsJsonValue = string | number | boolean | null | readonly (RunCancelledDefsJsonValue)[] | { readonly [key: string]: RunCancelledDefsJsonValue };

export interface RunCreated {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "plan_id": Uuid | null;
  readonly "revision_id": Uuid | null;
  readonly "revision_no": RunCreatedDefsJsonValue | null;
  readonly "kind": RunCreatedDefsJsonValue;
  readonly "requested_by": RunCreatedDefsJsonValue;
  readonly "bundle_digest": string;
  readonly "cause": RunCreatedDefsJsonValue;
  readonly "visa_id"?: Uuid;
  readonly "reason"?: string;
}

export type RunCreatedDefsJsonValue = string | number | boolean | null | readonly (RunCreatedDefsJsonValue)[] | { readonly [key: string]: RunCreatedDefsJsonValue };

export interface RunFinished {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "outcome": RunFinishedDefsJsonValue;
  readonly "counts_by_status": RunFinishedDefsJsonValue;
  readonly "stop_code"?: RunFinishedDefsJsonValue | null;
  readonly "cause"?: RunFinishedDefsCause;
}

export interface RunFinishedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (RunFinishedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface RunFinishedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type RunFinishedDefsJsonValue = string | number | boolean | null | readonly (RunFinishedDefsJsonValue)[] | { readonly [key: string]: RunFinishedDefsJsonValue };

export interface RunHealth {
  readonly "health": string;
  readonly "reasons": readonly (string)[];
}

export interface RunPaused {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "reason": RunPausedDefsJsonValue;
  readonly "by": RunPausedDefsJsonValue;
  readonly "pause_source": RunPausedDefsJsonValue;
  readonly "stop_code"?: RunPausedDefsJsonValue | null;
  readonly "cause"?: RunPausedDefsCause;
}

export interface RunPausedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (RunPausedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface RunPausedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type RunPausedDefsJsonValue = string | number | boolean | null | readonly (RunPausedDefsJsonValue)[] | { readonly [key: string]: RunPausedDefsJsonValue };

export interface RunResumed {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "by": RunResumedDefsJsonValue;
  readonly "previous_stop_code"?: RunResumedDefsJsonValue | null;
  readonly "previous_pause_source"?: RunResumedDefsJsonValue | null;
  readonly "cause"?: RunResumedDefsCause;
}

export interface RunResumedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (RunResumedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface RunResumedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type RunResumedDefsJsonValue = string | number | boolean | null | readonly (RunResumedDefsJsonValue)[] | { readonly [key: string]: RunResumedDefsJsonValue };

export interface RunStarted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_count": RunStartedDefsJsonValue;
  readonly "ready_count": RunStartedDefsJsonValue;
  readonly "bundle_digest": string;
  readonly "review_grouping": RunStartedDefsJsonValue;
  readonly "cause"?: RunStartedDefsCause;
}

export interface RunStartedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (RunStartedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface RunStartedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type RunStartedDefsJsonValue = string | number | boolean | null | readonly (RunStartedDefsJsonValue)[] | { readonly [key: string]: RunStartedDefsJsonValue };

export interface RunTimelineView {
  readonly "items": readonly ({ readonly [key: string]: RunTimelineViewDefsJsonValue })[];
  readonly "next_after": string | null;
}

export type RunTimelineViewDefsJsonValue = string | number | boolean | null | readonly (RunTimelineViewDefsJsonValue)[] | { readonly [key: string]: RunTimelineViewDefsJsonValue };

export interface RunView {
  readonly "run_id": Uuid;
  readonly "kind": "plan" | "review_request" | "readiness_audit" | "adhoc";
  readonly "plan_id": Uuid | null;
  readonly "plan_alias": string;
  readonly "revision_no": number | null;
  readonly "status": string;
  readonly "stop_code": string | null;
  readonly "unmetered": boolean;
  readonly "health": { readonly [key: string]: RunViewDefsJsonValue };
  readonly "counts_by_status": { readonly [key: string]: RunViewDefsJsonValue };
  readonly "started_at": IsoDateTime | null;
  readonly "finished_at": IsoDateTime | null;
  readonly "review_grouping": string;
  readonly "bundle_digest": string;
  readonly "work_policy_default": { readonly [key: string]: RunViewDefsJsonValue } | null;
  readonly "autopilot": boolean;
  readonly "row_version": number;
  readonly "pause_source"?: string | null;
  readonly "selection"?: { readonly [key: string]: RunViewDefsJsonValue } | null;
}

export type RunViewDefsJsonValue = string | number | boolean | null | readonly (RunViewDefsJsonValue)[] | { readonly [key: string]: RunViewDefsJsonValue };

export interface RunWaiting {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "waiting": RunWaitingDefsJsonValue;
  readonly "cause"?: RunWaitingDefsCause;
}

export interface RunWaitingDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (RunWaitingDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface RunWaitingDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type RunWaitingDefsJsonValue = string | number | boolean | null | readonly (RunWaitingDefsJsonValue)[] | { readonly [key: string]: RunWaitingDefsJsonValue };

export interface RunsView {
  readonly "items": readonly ({ readonly [key: string]: RunsViewDefsJsonValue })[];
  readonly "next_after": string | null;
}

export type RunsViewDefsJsonValue = string | number | boolean | null | readonly (RunsViewDefsJsonValue)[] | { readonly [key: string]: RunsViewDefsJsonValue };

export interface RuntimeCapabilitiesView {
  readonly "runtime_id": string;
  readonly "adapter_version": string;
  readonly "records": readonly (RuntimeCapabilitiesViewRecordsItem)[];
}

export type RuntimeCapabilitiesViewDefsIsolationProfile = "none" | "worktree" | "landlock" | "container" | string;

export interface RuntimeCapabilitiesViewRecordsItem {
  readonly "capability": Capability;
  readonly "status": "native" | "adapted" | "unsupported" | "unknown";
  readonly "evidence": string;
  readonly "tested_runtime_version": string | null;
  readonly "limitations": string;
  readonly "last_verified_at": string | null;
  readonly "source": "static" | "verified";
  readonly "verification_context"?: RuntimeCapabilitiesViewRecordsItemVerificationContextVariant1 | null;
}

export interface RuntimeCapabilitiesViewRecordsItemVerificationContextVariant1 {
  readonly "host_id": Uuid;
  readonly "binary_sha256": string;
  readonly "os": string;
  readonly "kernel": string;
  readonly "adapter_version": string;
  readonly "isolation_profile": RuntimeCapabilitiesViewDefsIsolationProfile;
  readonly "launch_config_digest": string;
}

export type RuntimesView = readonly (RuntimesViewItem)[];

export interface RuntimesViewItem {
  readonly "runtime_id": string;
  readonly "registered": boolean;
  readonly "adapter_version": string;
  readonly "installations": readonly (RuntimesViewItemInstallationsItem)[];
  readonly "allowed_in_scope": boolean;
}

export interface RuntimesViewItemInstallationsItem {
  readonly "host_id": Uuid;
  readonly "version": string | null;
  readonly "auth_state": "ok" | "missing" | "expired" | "unknown";
  readonly "detected_at": IsoDateTime;
}

export type SaveDraftDefsDraftChange = SaveDraftDefsDraftChangeVariant1 | SaveDraftDefsDraftChangeVariant2 | SaveDraftDefsDraftChangeVariant3 | SaveDraftDefsDraftChangeVariant4 | SaveDraftDefsDraftChangeVariant5 | ReplaceTextChange;

export interface SaveDraftDefsDraftChangeVariant1 {
  readonly "op": "patch";
  readonly "target": string;
  readonly "merge_patch": { readonly [key: string]: unknown };
}

export interface SaveDraftDefsDraftChangeVariant2 {
  readonly "op": "add";
  readonly "kind": "phase" | "item" | "unit" | "requirement" | "criterion" | "check" | "decision" | "material" | "plan_relation";
  readonly "entity": { readonly [key: string]: unknown };
  readonly "after"?: string;
}

export interface SaveDraftDefsDraftChangeVariant3 {
  readonly "op": "remove";
  readonly "target": string;
  readonly "cascade"?: boolean;
}

export interface SaveDraftDefsDraftChangeVariant4 {
  readonly "op": "move";
  readonly "target": string;
  readonly "after"?: string;
  readonly "before"?: string;
}

export interface SaveDraftDefsDraftChangeVariant5 {
  readonly "op": "rekey";
  readonly "target": string;
  readonly "new_key": string;
}

export interface ScopeGrantSpec {
  readonly "scope_id": Uuid;
  readonly "permissions": readonly (string)[];
}

export interface ScopeRefDto {
  readonly "kind": "instance" | "workspace" | "project" | "plan" | "run" | "host";
  readonly "id": Uuid;
}

export interface SearchMemory {
  readonly "project_id": Uuid;
  readonly "query"?: string;
  readonly "include_shared"?: boolean;
  readonly "limit"?: number;
  readonly "scope"?: SearchMemoryScope;
}

export interface SearchMemoryScope {
  readonly "kind": "project" | "namespace" | "global";
  readonly "namespace"?: string;
}

export type SessionEvent = SessionEventDtoVariant1 | SessionEventDtoVariant2 | SessionEventDtoVariant3 | SessionEventDtoVariant4 | SessionEventDtoVariant5 | SessionEventDtoVariant6 | SessionEventDtoVariant7 | SessionEventDtoVariant8 | SessionEventDtoVariant9;

export interface SessionEventDtoDefsProviderFailure {
  readonly "error_class": ErrorClass;
  readonly "code": string;
  readonly "retryable": boolean;
  readonly "safe_message": string;
  readonly "retry_after_seconds": number | null;
  readonly "scope": "request" | "session" | "account" | "provider" | null;
  readonly "evidence": "structured" | "text" | "process";
  readonly "details"?: { readonly [key: string]: string | number | boolean | null };
}

export interface SessionEventDtoVariant1 {
  readonly "type": "session_started";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "session_ref": string | null;
  readonly "model": string | null;
  readonly "runtime_version": string | null;
}

export interface SessionEventDtoVariant2 {
  readonly "type": "text_delta";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "channel": "assistant" | "reasoning";
  readonly "text": string;
}

export interface SessionEventDtoVariant3 {
  readonly "type": "tool_requested";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "call_id": string;
  readonly "tool": string;
  readonly "args_preview": string;
  readonly "args_digest": string;
}

export interface SessionEventDtoVariant4 {
  readonly "type": "tool_completed";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "call_id": string;
  readonly "status": "ok" | "error" | "denied";
  readonly "duration_ms": number | null;
}

export interface SessionEventDtoVariant5 {
  readonly "type": "usage_reported";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "usage": UsageReport;
  readonly "cumulative": boolean;
}

export interface SessionEventDtoVariant6 {
  readonly "type": "checkpoint_available";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "session_ref": string;
}

export interface SessionEventDtoVariant7 {
  readonly "type": "cancel_ignored";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "signal": "SIGINT" | "SIGTERM";
}

export interface SessionEventDtoVariant8 {
  readonly "type": "session_completed";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "stop_reason": "end_turn" | "max_turns" | "max_tokens" | "stop_sequence" | "other";
  readonly "final_text_digest": string;
}

export interface SessionEventDtoVariant9 {
  readonly "type": "session_failed";
  readonly "seq": number;
  readonly "at": IsoDateTime;
  readonly "failure": SessionEventDtoDefsProviderFailure;
}

export interface SignalView {
  readonly "signal_id": Uuid;
  readonly "source": "extract";
  readonly "observed_at": IsoDateTime;
  readonly "sessions_known": number;
  readonly "sessions_success": number;
  readonly "evidence_dependency": "independent" | "exposed" | "unknown";
  readonly "tests_total": number;
  readonly "tests_passed": number;
  readonly "activity": SignalViewDefsActivityRecord;
}

export interface SignalViewDefsActivityRecord {
  readonly "id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "scope_id": Uuid;
  readonly "source_kind": "attempt" | "client_session";
  readonly "source_key": string;
  readonly "run_id": Uuid | null;
  readonly "task_id": Uuid | null;
  readonly "attempt_id": Uuid | null;
  readonly "outcome": "success" | "failure" | "unknown";
  readonly "observed_at": IsoDateTime;
  readonly "pathology_codes": readonly ("file_reread" | "tool_error_loop" | "no_op_run" | "no_verify" | "cache_miss" | "retrieval_stuffing" | "protected_write" | "static_context" | "fanout")[];
  readonly "summary_digest": string;
  readonly "task_outcome": "success" | "failure" | "unknown" | null;
  readonly "exposure_coverage": "complete" | "unknown";
  readonly "exposed_lesson_refs": readonly (SignalViewDefsExposedLessonRef)[];
  readonly "detector_evidence": readonly (SignalViewDefsDetectorEvidence)[];
}

export interface SignalViewDefsDetectorEvidence {
  readonly "detector_version": string;
  readonly "input_schema_version": string;
  readonly "relevant_metrics": { readonly [key: string]: SignalViewDefsJsonValue };
  readonly "thresholds": { readonly [key: string]: SignalViewDefsJsonValue };
  readonly "source_refs": readonly ({ readonly [key: string]: SignalViewDefsJsonValue })[];
  readonly "coverage": { readonly [key: string]: SignalViewDefsJsonValue };
  readonly "decision": string;
  readonly "severity": string | null;
  readonly "population": { readonly [key: string]: SignalViewDefsJsonValue };
  readonly "exclusions": { readonly [key: string]: SignalViewDefsJsonValue };
  readonly "alternative_explanations": readonly (string)[];
  readonly "suggested_investigation": string;
}

export interface SignalViewDefsExposedLessonRef {
  readonly "id": Uuid;
  readonly "version": string;
  readonly "content_digest": string;
}

export type SignalViewDefsJsonValue = string | number | boolean | null | readonly (SignalViewDefsJsonValue)[] | { readonly [key: string]: SignalViewDefsJsonValue };

export interface SignalsView {
  readonly "items": readonly (SignalView)[];
  readonly "next_cursor": string | null;
  readonly "has_more": boolean;
}

export interface SimulationViewDefsRange {
  readonly "min": number;
  readonly "max": number;
}

export interface SpecDiffViewPlanFieldsItem {
  readonly "pointer": string;
  readonly "op": "add" | "remove" | "replace";
  readonly "before": unknown;
  readonly "after": unknown;
}

export interface StageCompleted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "task_id": Uuid;
  readonly "stage_record_id": Uuid;
  readonly "stage_id": string;
  readonly "stage_type": StageCompletedDefsJsonValue;
  readonly "state": StageCompletedDefsJsonValue;
  readonly "diagnostics": StageCompletedDefsJsonValue;
  readonly "step_ids": readonly (Uuid)[];
  readonly "step_states": StageCompletedDefsJsonValue;
  readonly "output_ids": readonly (Uuid)[];
  readonly "check_execution_ids": readonly (Uuid)[];
  readonly "review_ids": readonly (Uuid)[];
  readonly "decision_ids": readonly (Uuid)[];
  readonly "effect_ids": readonly (Uuid)[];
  readonly "observation_refs": readonly (StageCompletedDefsJsonValue)[];
  readonly "timing": StageCompletedDefsJsonValue;
  readonly "coverage": StageCompletedDefsJsonValue;
  readonly "cause": StageCompletedDefsJsonValue;
  readonly "outcome_kind"?: StageCompletedDefsJsonValue | null;
  readonly "error_code"?: StageCompletedDefsJsonValue | null;
}

export type StageCompletedDefsJsonValue = string | number | boolean | null | readonly (StageCompletedDefsJsonValue)[] | { readonly [key: string]: StageCompletedDefsJsonValue };

export interface StageStarted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "task_id": Uuid;
  readonly "stage_record_id": Uuid;
  readonly "stage_id": string;
  readonly "stage_type": StageStartedDefsJsonValue;
  readonly "round_no": StageStartedDefsJsonValue;
  readonly "mode": StageStartedDefsJsonValue;
  readonly "skipped_stage_ids": readonly (string)[];
  readonly "input_digest": string;
  readonly "feedback_refs": StageStartedDefsJsonValue;
  readonly "step_refs": readonly (StageStartedDefsJsonValue)[];
  readonly "effective_config_digest": string;
  readonly "reconfiguration_ids": readonly (Uuid)[];
  readonly "cause": StageStartedDefsJsonValue;
  readonly "session_mode"?: StageStartedDefsJsonValue | null;
  readonly "retry_of_id"?: Uuid | null;
  readonly "input_output_id"?: Uuid | null;
}

export type StageStartedDefsJsonValue = string | number | boolean | null | readonly (StageStartedDefsJsonValue)[] | { readonly [key: string]: StageStartedDefsJsonValue };

export interface StartAutopilot {
  readonly "project_id": Uuid;
  readonly "reason": string;
  readonly "clear_emergency"?: boolean;
  readonly "new_session"?: boolean;
  readonly "limits"?: StartAutopilotLimitsVariant1 | null;
}

export interface StartAutopilotLimitsVariant1 {
  readonly "max_runs"?: number;
  readonly "max_wall_seconds"?: number;
  readonly "max_auto_decisions"?: number;
}

export interface StartRun {
  readonly "plan_id": Uuid;
  readonly "revision_id": Uuid;
  readonly "readiness_report_id": Uuid | null;
  readonly "overrides": { readonly [key: string]: StartRunDefsJsonValue };
  readonly "reason": string;
  readonly "autopilot"?: boolean;
  readonly "selection"?: StartRunSelectionVariant1 | null;
  readonly "mode"?: "full" | "progressive_per_phase";
  readonly "visa_id"?: Uuid;
}

export type StartRunDefsJsonValue = string | number | boolean | null | readonly (StartRunDefsJsonValue)[] | { readonly [key: string]: StartRunDefsJsonValue };

export interface StartRunResult {
  readonly "run_id": Uuid;
  readonly "status": string;
  readonly "task_count": number;
  readonly "ready_task_ids": readonly (Uuid)[];
  readonly "bundle_digest": string;
  readonly "queued": boolean;
}

export interface StartRunSelectionVariant1 {
  readonly "task_keys"?: readonly (string)[];
  readonly "phases"?: readonly (string)[];
  readonly "stop_after"?: string;
}

export interface StepView {
  readonly "step_id": Uuid;
  readonly "role": string;
  readonly "purpose": string;
  readonly "parent_step_id": Uuid | null;
  readonly "runtime_id": string;
  readonly "model": string;
  readonly "route_reason": string;
  readonly "session_mode": string;
  readonly "fresh_reason": string | null;
  readonly "session_fingerprint_digest": string;
  readonly "state": string;
  readonly "usage": { readonly [key: string]: StepViewDefsJsonValue } | null;
  readonly "repairs": readonly (string)[];
  readonly "schema_errors": readonly ({ readonly [key: string]: StepViewDefsJsonValue })[];
  readonly "route_snapshot": { readonly [key: string]: StepViewDefsJsonValue } | null;
  readonly "runtime_observation": { readonly [key: string]: StepViewDefsJsonValue } | null;
  readonly "context_manifest_id": Uuid;
  readonly "transcript_file_version_id": Uuid | null;
  readonly "raw_result_file_version_id": Uuid | null;
  readonly "payload_visibility": "available" | "restricted" | "unavailable";
  readonly "result"?: { readonly [key: string]: StepViewDefsJsonValue };
}

export type StepViewDefsJsonValue = string | number | boolean | null | readonly (StepViewDefsJsonValue)[] | { readonly [key: string]: StepViewDefsJsonValue };

export interface StopAutopilot {
  readonly "project_id": Uuid;
  readonly "reason": string;
  readonly "emergency"?: boolean;
}

export interface TaskAccepted {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "clearance": TaskAcceptedDefsJsonValue;
  readonly "carried_forward": TaskAcceptedDefsJsonValue;
  readonly "attempt_id"?: Uuid | null;
  readonly "output_id"?: Uuid | null;
  readonly "cause"?: TaskAcceptedDefsCause;
  readonly "carry_forward_id"?: Uuid;
}

export interface TaskAcceptedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (TaskAcceptedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface TaskAcceptedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type TaskAcceptedDefsJsonValue = string | number | boolean | null | readonly (TaskAcceptedDefsJsonValue)[] | { readonly [key: string]: TaskAcceptedDefsJsonValue };

export interface TaskAssigned {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "assignment_id": Uuid;
  readonly "attempt_no": TaskAssignedDefsJsonValue;
  readonly "attempt_state": TaskAssignedDefsJsonValue;
  readonly "cause": TaskAssignedDefsJsonValue;
  readonly "previous_attempt_id"?: Uuid | null;
}

export type TaskAssignedDefsJsonValue = string | number | boolean | null | readonly (TaskAssignedDefsJsonValue)[] | { readonly [key: string]: TaskAssignedDefsJsonValue };

export interface TaskAttemptsView {
  readonly "attempts": readonly ({ readonly [key: string]: TaskAttemptsViewDefsJsonValue })[];
}

export type TaskAttemptsViewDefsJsonValue = string | number | boolean | null | readonly (TaskAttemptsViewDefsJsonValue)[] | { readonly [key: string]: TaskAttemptsViewDefsJsonValue };

export interface TaskCreated {
  readonly "task_id": Uuid;
  readonly "kind": "unit" | "item" | "item_gate" | "phase_gate" | "plan_acceptance" | "integration" | "followup" | "group_review" | "plan_audit" | "adhoc";
  readonly "revision_id": Uuid | null;
  readonly "entity_id": Uuid | null;
  readonly "origin": null | TaskCreatedOriginVariant2;
  readonly "cause": TaskCreatedDefsCause;
  readonly "run_id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "initial_state": "blocked" | "ready";
  readonly "position": number;
  readonly "parent_task_id": Uuid | null;
}

export interface TaskCreatedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (TaskCreatedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface TaskCreatedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export interface TaskCreatedOriginVariant2 {
  readonly "source_task_id": Uuid | null;
  readonly "finding_ids": readonly (Uuid)[];
  readonly "reason_code": string;
}

export interface TaskFailed {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "code": TaskFailedDefsJsonValue;
  readonly "attempt_id"?: Uuid | null;
  readonly "cause"?: TaskFailedDefsCause;
}

export interface TaskFailedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (TaskFailedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface TaskFailedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type TaskFailedDefsJsonValue = string | number | boolean | null | readonly (TaskFailedDefsJsonValue)[] | { readonly [key: string]: TaskFailedDefsJsonValue };

export interface TaskLiveControlView {
  readonly "row_version": number;
  readonly "assignment_id": Uuid | null;
  readonly "fencing_token": number | null;
  readonly "active_step_id": Uuid | null;
  readonly "cancellation_requested": boolean;
  readonly "pending_controls": readonly ("reroute_task" | "override_actor" | "steer_task")[];
  readonly "steps": readonly (TaskLiveControlViewStepsItem)[];
  readonly "selected_step_id": Uuid | null;
  readonly "tool_calls": readonly (TaskLiveControlViewToolCallsItem)[];
  readonly "next_call_id": string | null;
  readonly "incidents"?: readonly (TaskLiveControlViewIncidentsItem)[];
}

export interface TaskLiveControlViewIncidentsItem {
  readonly "gate_id": Uuid;
  readonly "branch": "A" | "B" | "C";
  readonly "authority": "owner" | "coordinator";
  readonly "action_digest": string | null;
  readonly "stop_after": Uuid | null;
}

export interface TaskLiveControlViewStepsItem {
  readonly "step_id": Uuid;
  readonly "role": string;
  readonly "state": string;
  readonly "coverage": "complete" | "partial" | "unavailable";
}

export interface TaskLiveControlViewToolCallsItem {
  readonly "call_id": string;
  readonly "tool": string | null;
  readonly "duration_ms": number | null;
  readonly "coverage": "complete" | "partial";
}

export interface TaskReady {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "display_key": TaskReadyDefsJsonValue;
  readonly "reason": TaskReadyDefsJsonValue;
  readonly "cause": TaskReadyDefsJsonValue;
}

export type TaskReadyDefsJsonValue = string | number | boolean | null | readonly (TaskReadyDefsJsonValue)[] | { readonly [key: string]: TaskReadyDefsJsonValue };

export interface TaskReworkRequired {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "attempt_id": Uuid;
  readonly "reason": TaskReworkRequiredDefsJsonValue;
  readonly "round": TaskReworkRequiredDefsJsonValue;
  readonly "input_output_id": Uuid;
  readonly "check_execution_ids": readonly (Uuid)[];
  readonly "cause": TaskReworkRequiredDefsJsonValue;
  readonly "fix_brief_id"?: Uuid | null;
  readonly "review_id"?: Uuid | null;
}

export type TaskReworkRequiredDefsJsonValue = string | number | boolean | null | readonly (TaskReworkRequiredDefsJsonValue)[] | { readonly [key: string]: TaskReworkRequiredDefsJsonValue };

export interface TaskSkipped {
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
  readonly "run_id": Uuid;
  readonly "task_id": Uuid;
  readonly "reason": TaskSkippedDefsJsonValue;
  readonly "by": TaskSkippedDefsJsonValue;
  readonly "cause"?: TaskSkippedDefsCause;
}

export interface TaskSkippedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (TaskSkippedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface TaskSkippedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export type TaskSkippedDefsJsonValue = string | number | boolean | null | readonly (TaskSkippedDefsJsonValue)[] | { readonly [key: string]: TaskSkippedDefsJsonValue };

export interface TaskView {
  readonly "task_id": Uuid;
  readonly "display_key": string;
  readonly "kind": string;
  readonly "status": string;
  readonly "blocking_reason": { readonly [key: string]: TaskViewDefsJsonValue } | null;
  readonly "review_mode": string;
  readonly "review_profile": string | null;
  readonly "work_policy": { readonly [key: string]: TaskViewDefsJsonValue } | null;
  readonly "attempts": readonly ({ readonly [key: string]: TaskViewDefsJsonValue })[];
  readonly "accepted_output_id": Uuid | null;
  readonly "check_fix_rounds": number;
  readonly "review_rounds": number;
  readonly "row_version": number;
  readonly "gate_members"?: readonly (Uuid)[];
  readonly "followups"?: readonly (Uuid)[];
}

export type TaskViewDefsJsonValue = string | number | boolean | null | readonly (TaskViewDefsJsonValue)[] | { readonly [key: string]: TaskViewDefsJsonValue };

export interface TaskWaitChanged {
  readonly "task_id": Uuid;
  readonly "attempt_id": Uuid | null;
  readonly "previous_code": string | null;
  readonly "code": string | null;
  readonly "started_at": IsoDateTime | null;
  readonly "finished_at": IsoDateTime | null;
  readonly "cause": TaskWaitChangedDefsCause;
  readonly "run_id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "project_id": Uuid;
}

export interface TaskWaitChangedDefsCause {
  readonly "trigger_kind": "manual_start" | "dependency_satisfied" | "stage_outcome" | "check_failed" | "review_findings" | "retry" | "lease_recovery" | "operator_resume" | "reconfigure" | "observation" | "run_start" | "followup" | "integration" | "wait_changed" | "monitor" | "policy_resolved" | "carry_forward" | "cancel" | "timeout" | "timer" | "subscription" | "restart" | "skip" | "decision_answered" | "manual_verdict";
  readonly "advance_rule": string | null;
  readonly "reason_codes": readonly (string)[];
  readonly "refs": readonly (TaskWaitChangedDefsEntityRef)[];
  readonly "command_id"?: string;
  readonly "source_event_id"?: Uuid;
}

export interface TaskWaitChangedDefsEntityRef {
  readonly "kind": "run" | "task" | "attempt" | "stage" | "step" | "output" | "check" | "review" | "decision_request" | "decision" | "effect" | "recovery" | "fix_brief" | "finding" | "reconfiguration";
  readonly "id": Uuid;
}

export interface TasksView {
  readonly "tasks": readonly ({ readonly [key: string]: TasksViewDefsJsonValue })[];
  readonly "edges": readonly ({ readonly [key: string]: TasksViewDefsJsonValue })[];
}

export type TasksViewDefsJsonValue = string | number | boolean | null | readonly (TasksViewDefsJsonValue)[] | { readonly [key: string]: TasksViewDefsJsonValue };

export type TokenKind = (typeof TokenKindValues)[number];

export const TokenKindValues = ["personal", "worker", "assignment"] as const;

export interface TokenSummaryView {
  readonly "token_id": Uuid;
  readonly "kind": TokenKind;
  readonly "name": string;
  readonly "prefix": string;
  readonly "scope_id": Uuid | null;
  readonly "permissions": readonly (string)[] | null;
  readonly "state": "active" | "expired" | "revoked";
  readonly "expires_at": IsoDateTime | null;
  readonly "last_used_at": IsoDateTime | null;
  readonly "created_at": IsoDateTime;
  readonly "superseded_by": Uuid | null;
  readonly "assignment_id": Uuid | null;
  readonly "step_id": Uuid | null;
  readonly "scope_grants"?: readonly (ScopeGrantSpec)[] | null;
}

export interface UsageReport {
  readonly "input_tokens": number | null;
  readonly "output_tokens": number | null;
  readonly "cache_read_tokens": number | null;
  readonly "cache_write_tokens": number | null;
  readonly "reasoning_tokens": number | null;
  readonly "cost_usd_micros": number | null;
  readonly "status": UsageStatus;
  readonly "source": string;
  readonly "subagents": UsageReportDtoSubagents;
}

export interface UsageReportDtoSubagents {
  readonly "used": boolean | null;
  readonly "disclosed": boolean;
}

export type UsageStatus = (typeof UsageStatusValues)[number];

export const UsageStatusValues = ["reported", "estimated", "unknown"] as const;

export type Uuid = string;

export interface ValidateForExecution {
  readonly "plan_id": Uuid;
  readonly "revision_id": Uuid;
  readonly "semantic_audit"?: boolean;
  readonly "scope"?: ValidateForExecutionScope;
  readonly "overrides"?: { readonly [key: string]: ValidateForExecutionDefsJsonValue };
  readonly "selection"?: ValidateForExecutionSelectionVariant1 | null;
  readonly "mode"?: "full" | "progressive_per_phase";
}

export type ValidateForExecutionDefsJsonValue = string | number | boolean | null | readonly (ValidateForExecutionDefsJsonValue)[] | { readonly [key: string]: ValidateForExecutionDefsJsonValue };

export interface ValidateForExecutionResult {
  readonly "report_id": Uuid;
  readonly "status": "ready" | "ready_with_advisories" | "not_ready";
  readonly "findings": readonly ({ readonly [key: string]: ValidateForExecutionResultDefsJsonValue })[];
  readonly "estimate": { readonly [key: string]: ValidateForExecutionResultDefsJsonValue };
  readonly "inputs_digest": string;
  readonly "start_request_digest": string;
  readonly "work_policies": { readonly [key: string]: ValidateForExecutionResultDefsJsonValue };
  readonly "audit_run_id"?: Uuid;
}

export type ValidateForExecutionResultDefsJsonValue = string | number | boolean | null | readonly (ValidateForExecutionResultDefsJsonValue)[] | { readonly [key: string]: ValidateForExecutionResultDefsJsonValue };

export interface ValidateForExecutionScope {
  readonly "kind": "plan" | "phases";
  readonly "phase_keys"?: readonly (string)[];
}

export interface ValidateForExecutionSelectionVariant1 {
  readonly "task_keys"?: readonly (string)[];
  readonly "phases"?: readonly (string)[];
  readonly "stop_after"?: string;
}

export interface VerifyStorageResult {
  readonly "checked_levels": readonly ("relational" | "specification" | "execution" | "files" | "cryptographic" | "authorization" | "recovery")[];
  readonly "findings": readonly (VerifyStorageResultFindingsItem)[];
  readonly "counts": VerifyStorageResultCounts;
}

export interface VerifyStorageResultCounts {
  readonly "error": number;
  readonly "warning": number;
  readonly "info": number;
}

export interface VerifyStorageResultFindingsItem {
  readonly "code": string;
  readonly "severity": "error" | "warning" | "info";
  readonly "level": "relational" | "specification" | "execution" | "files" | "cryptographic" | "authorization" | "recovery";
  readonly "target": VerifyStorageResultFindingsItemTarget;
  readonly "referenced_by": readonly (VerifyStorageResultFindingsItemReferencedByItem)[];
  readonly "repairability": "none" | "safe";
  readonly "detail": string;
}

export interface VerifyStorageResultFindingsItemReferencedByItem {
  readonly "kind": string;
  readonly "id": string;
}

export interface VerifyStorageResultFindingsItemTarget {
  readonly "kind": string;
  readonly "id": string;
  readonly "workspace_id"?: Uuid;
}

export interface WorkerCapabilities {
  readonly "runtimes": readonly (string)[];
  readonly "isolation_profiles": readonly ("none" | "worktree" | "landlock" | "container" | string)[];
  readonly "max_concurrency": number;
  readonly "labels": readonly (string)[];
  readonly "platform": WorkerCapabilitiesDefsHostPlatform;
  readonly "planner_version": string;
}

export interface WorkerCapabilitiesDefsHostPlatform {
  readonly "os": HostOs;
  readonly "arch": HostArch;
}

export interface WorkerView {
  readonly "worker_id": Uuid;
  readonly "workspace_id": Uuid;
  readonly "host_id": Uuid;
  readonly "display_name": string;
  readonly "state": "online" | "draining" | "offline" | "retired";
  readonly "capabilities": WorkerCapabilities;
  readonly "last_heartbeat_at": IsoDateTime | null;
  readonly "row_version": number;
}

export interface WorkspaceSummaryView {
  readonly "workspace_id": Uuid;
  readonly "slug": string;
  readonly "title": string;
  readonly "state": "active" | "suspended" | "archived";
}

export interface CheckResultDefsCheckResult {
  readonly id: string;
  readonly status: "ok" | "warn" | "fail";
  readonly message: string;
  readonly fix?: string | null;
}
