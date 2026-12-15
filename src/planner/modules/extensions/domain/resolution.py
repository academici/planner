"""Which version of a resource a scope or a run reads (extensions §4.12)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import NotFound, PreconditionFailed
from planner.kernel.outcomes import Diagnostic, Severity
from planner.modules.extensions.domain.keys import LATEST, SemVer
from planner.modules.extensions.domain.pack import TRUST_RANK, PackState, PackTrust

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

    from planner.kernel.ids import ResourceVersionId
    from planner.modules.extensions.domain.keys import (
        PackId,
        PackSlug,
        PackVersionId,
        ResourceKey,
        VersionConstraint,
    )
    from planner.modules.extensions.domain.kinds import ResourceKind
    from planner.modules.extensions.domain.pack import PackPins, PackVersionSummary
    from planner.modules.extensions.domain.resource import ResourceVersionSummary

__all__ = [
    "CandidateRow",
    "PackChoice",
    "ResolutionDecision",
    "ResolutionOutcome",
    "ResourcePin",
    "choices_from_pins",
    "choose_pack_versions",
    "config_choices",
    "parse_resource_pin",
    "require_chosen",
    "resolve",
]


@dataclass(frozen=True, slots=True)
class PackChoice:
    pack_id: PackId
    slug: PackSlug
    version_id: PackVersionId
    version: SemVer
    trust: PackTrust
    priority: int


@dataclass(frozen=True, slots=True)
class CandidateRow:
    pack: PackSlug
    version: str
    digest: str
    verdict: str
    reason: str


class ResolutionOutcome(StrEnum):
    CHOSEN = "chosen"
    NO_CANDIDATES = "no_candidates"
    QUARANTINED = "quarantined"
    PIN_UNSATISFIED = "pin_unsatisfied"


@dataclass(frozen=True, slots=True)
class ResolutionDecision:
    chosen: ResourceVersionSummary | None
    candidates: tuple[CandidateRow, ...]
    outcome: ResolutionOutcome = ResolutionOutcome.CHOSEN
    kind: str = ""
    key: str = ""


@dataclass(frozen=True, slots=True)
class ResourcePin:
    digest: str | None = None
    version: str | None = None

    def matches(self, row: ResourceVersionSummary) -> bool:
        if self.digest is not None:
            return row.digest == self.digest
        return str(row.version) == self.version


def parse_resource_pin(text: str) -> ResourcePin:
    return ResourcePin(digest=text) if text.startswith("sha256:") else ResourcePin(version=text)


def _choice(row: PackVersionSummary, priorities: Mapping[PackSlug, int]) -> PackChoice:
    return PackChoice(
        pack_id=row.pack_id,
        slug=row.slug,
        version_id=row.version_id,
        version=row.version,
        trust=row.trust,
        priority=priorities.get(row.slug, row.priority),
    )


def choose_pack_versions(
    enabled: Sequence[PackSlug],
    constraints: Mapping[PackSlug, VersionConstraint],
    installed: Sequence[PackVersionSummary],
    *,
    priorities: Mapping[PackSlug, int] | None = None,
) -> tuple[tuple[PackChoice, ...], tuple[Diagnostic, ...]]:
    choices: list[PackChoice] = []
    diagnostics: list[Diagnostic] = []
    for slug in sorted(set(enabled)):
        constraint = constraints.get(slug, LATEST)
        fitting = [
            row
            for row in installed
            if row.slug == slug and row.state is PackState.ACTIVE and constraint.matches(row.version)
        ]
        if fitting:
            newest = max(fitting, key=lambda row: _VersionOrder(row.version))
            choices.append(_choice(newest, priorities or {}))
        else:
            diagnostics.append(
                Diagnostic(
                    "PACK_NOT_INSTALLED",
                    f"no active version of pack {slug} satisfies {constraint}",
                    Severity.ERROR,
                    target=slug,
                    details={"pack": slug, "constraint": str(constraint)},
                )
            )
    return tuple(choices), tuple(diagnostics)


@dataclass(frozen=True, slots=True)
class _VersionOrder:
    version: SemVer

    def __lt__(self, other: _VersionOrder) -> bool:
        return self.version < other.version


def choices_from_pins(
    pins: PackPins,
    installed: Iterable[PackVersionSummary],
    *,
    priorities: Mapping[PackSlug, int] | None = None,
) -> tuple[PackChoice, ...]:
    by_id = {row.version_id: row for row in installed}
    choices: list[PackChoice] = []
    for slug in sorted(pins):
        row = by_id.get(pins[slug])
        if row is None or row.slug != slug or row.state is not PackState.ACTIVE:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                f"pinned version of pack {slug} is not available",
                details={"reason": "pinned_pack_missing", "pack": slug, "pack_version_id": str(pins[slug])},
            )
        choices.append(_choice(row, priorities or {}))
    return tuple(choices)


def _rank(choice: PackChoice) -> tuple[int, int, str]:
    return (-choice.priority, -TRUST_RANK[choice.trust], choice.slug)


def config_choices(choices: Iterable[PackChoice]) -> tuple[PackChoice, ...]:
    allowed = (choice for choice in choices if choice.trust in (PackTrust.BUILTIN, PackTrust.OPERATOR))
    return tuple(sorted(allowed, key=lambda choice: (choice.priority, choice.slug)))


def resolve(
    kind: ResourceKind,
    key: ResourceKey,
    choices: Sequence[PackChoice],
    versions: Sequence[ResourceVersionSummary],
    quarantine: frozenset[ResourceVersionId] | Collection[ResourceVersionId],
    pin: ResourcePin | None,
) -> ResolutionDecision:
    by_version = {choice.version_id: choice for choice in choices}
    ordered = sorted(
        (
            (by_version[row.pack_version_id], row)
            for row in versions
            if row.kind == kind and row.key == key and row.pack_version_id in by_version
        ),
        key=lambda pair: _rank(pair[0]),
    )
    chosen: ResourceVersionSummary | None = None
    rows: list[CandidateRow] = []
    any_pinned = False
    for choice, row in ordered:
        if pin is not None and not pin.matches(row):
            reason = "pin_mismatch"
        elif row.id in quarantine:
            any_pinned = True
            reason = "quarantined"
        elif chosen is None:
            any_pinned = True
            chosen, reason = row, "chosen"
        else:
            reason = "lower_priority"
        rows.append(CandidateRow(choice.slug, str(row.version), row.digest, row.verdict.value, reason))
    if chosen is not None:
        outcome = ResolutionOutcome.CHOSEN
    elif not ordered:
        outcome = ResolutionOutcome.NO_CANDIDATES
    elif pin is not None and not any_pinned:
        outcome = ResolutionOutcome.PIN_UNSATISFIED
    else:
        outcome = ResolutionOutcome.QUARANTINED
    return ResolutionDecision(chosen, tuple(rows), outcome, str(kind), key)


def require_chosen(
    decision: ResolutionDecision, *, missing_packs: Sequence[PackSlug] = ()
) -> ResourceVersionSummary:
    if decision.chosen is not None:
        return decision.chosen
    details = {"kind": decision.kind, "key": decision.key}
    if decision.outcome is ResolutionOutcome.QUARANTINED:
        raise PreconditionFailed(
            ErrorCode.RESOURCE_QUARANTINED, "every candidate is quarantined", details=details
        )
    if decision.outcome is ResolutionOutcome.PIN_UNSATISFIED:
        raise NotFound(
            ErrorCode.NOT_FOUND,
            "no candidate satisfies the pin",
            details={**details, "reason": "pin_unsatisfied"},
        )
    if missing_packs:
        raise NotFound(
            ErrorCode.NOT_FOUND,
            "no version of the pack can supply the resource",
            details={"kind": "pack_version", "pack": sorted(missing_packs)[0], "key": decision.key},
        )
    raise NotFound(ErrorCode.NOT_FOUND, "resource not found", details=details)
