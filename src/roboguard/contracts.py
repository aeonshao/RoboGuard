"""Typed data contracts passed between RoboGuard components.

Architecture placement: "Data contracts" in docs/ARCHITECTURE.md. These models are
the only shapes allowed to cross a component boundary (specialist -> finding
validator -> policy engine -> action service). They are frozen so a value cannot be
altered after a component hands it on.

What lives here vs. in a policy pack:
    * Here: the evaluation vocabulary fixed by POLICY_AUTHORING_GUIDE.md's canonical
      rule template (PASS/FAIL/UNKNOWN/NOT_APPLICABLE) and the assessment/action
      vocabulary the Policy Engine is specified to produce.
    * Not here: rule IDs, tier IDs, tier ordering, tier actions or any requirement
      text. Those are policy content, vary by pack and version, and are loaded at
      runtime by roboguard.policy.registry.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Status(StrEnum):
    """Outcome of evaluating one rule for one subject. Produced by evidence specialists.

    PENDING is deliberately absent: unfinished work can never be recorded as a finding.
    """

    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class RuleStatus(StrEnum):
    """Aggregate outcome of one rule across its subjects. Produced by the Policy Engine.

    PENDING means at least one obligation for the rule has no finding yet.
    """

    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    PENDING = "PENDING"


class Assessment(StrEnum):
    """Case-level assessment status produced only by the Policy Engine."""

    COMPLIANT = "COMPLIANT"
    VIOLATIONS_FOUND = "VIOLATIONS_FOUND"
    UNRESOLVED = "UNRESOLVED"
    INCOMPLETE = "INCOMPLETE"
    UNSUPPORTED = "UNSUPPORTED"  # outside the policy's scope: never reviewed as compliant


# Actions the Policy Engine proposes when no tier action applies. Tier actions
# themselves are policy content and come from TierDefinition.action_id.
RECORD_COMPLIANT = "RECORD_COMPLIANT"
REFER_MANUAL_ASSESSMENT = "REFER_MANUAL_ASSESSMENT"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ========================================================================================= policy
# Built by the Policy registry from a policy pack. Read-only for everyone else.


class TierDefinition(_Frozen):
    """One severity tier from a policy pack's tier table.

    Architecture: Policy registry output, consumed by the Policy Engine (action and
    approval mapping) and the Supervisor (routing metadata).
    `rank` is the tier's position in the pack's severity ordering, 1 = least severe.
    """

    tier_id: str
    rank: int
    tier_class: str = ""
    principal_evidence: str = ""
    action_id: str
    action_label: str = ""
    approval_required: bool


class Rule(_Frozen):
    """One rule from a policy pack, in the authoring guide's canonical template.

    Architecture: Policy registry output. The Supervisor receives the routing
    fields (rule_id, tier_id, capability, applicability); specialists receive the
    full rule for the rules they are assigned; the Policy Engine uses tier_id and
    the N/A permissions. Nothing outside the registry constructs a Rule.
    """

    rule_id: str
    title: str
    tier_id: str
    capability: str
    subject: str
    applicability: str
    required_evidence: str
    requirement: str
    outcome_criteria: dict[Status, str]
    boundary: str
    rule_na_permitted: bool
    subject_na_permitted: bool


# =========================================================================================== case


class CaseContext(_Frozen):
    """Everything one review run is pinned to; fixed at ingestion.

    Architecture: created by the Workflow and case state manager at lifecycle step
    1 (Ingest) and attached to every task, finding and decision so a run can be
    replayed exactly. Changing any field means a new run, never a silent update.
    """

    case_id: str
    revision: int
    policy_id: str
    policy_version: str
    policy_profile: str
    policy_sha256: str
    reference_date: date
    evidence_snapshot_id: str


class EvidenceRef(_Frozen):
    """Pointer to where evidence lives. Carries a location, never raw artifact text.

    Architecture: produced by the Evidence gateway and specialists; checked by the
    Finding validator. Keeping text out of references is what lets decision-side
    components (Adjudicator, Policy Engine) avoid seeing untrusted content.
    """

    artifact: str = Field(
        description="'submission' for submitted content, else a supplemental or external ID"
    )
    locator: str = Field(description="RFC 6901 JSON pointer, e.g. /content/robot/model")


class ToolOutcome(StrEnum):
    """Typed result of any evidence tool call (architecture: "Tool failures").

    Only NOT_FOUND_IN_COMPLETE_SCOPE may support an absence finding. UNAVAILABLE,
    FORBIDDEN and INVALID are tool failures and are never negative evidence.
    """

    FOUND = "FOUND"
    NOT_FOUND_IN_COMPLETE_SCOPE = "NOT_FOUND_IN_COMPLETE_SCOPE"
    UNAVAILABLE = "UNAVAILABLE"
    FORBIDDEN = "FORBIDDEN"
    INVALID = "INVALID"


class ToolResult(_Frozen):
    """Envelope returned by every MCP evidence tool.

    Architecture: produced by RoboGuard MCP and External MCP tools; consumed by
    specialists and re-checked by the Finding validator. `scope` names what was
    inspected so an absence claim can cite it.
    """

    outcome: ToolOutcome
    scope: str
    scope_complete: bool
    data: dict[str, Any] | list[Any] | None = None
    sources: tuple[EvidenceRef, ...] = ()
    message: str = ""


class Quantity(_Frozen):
    """A normalized numeric value used in a mechanical comparison.

    Architecture: produced by deterministic tools (compare_quantity, spec_check)
    and recomputed by the Finding validator rather than trusted from an LLM.
    """

    name: str
    value: float
    unit: str
    source: EvidenceRef | None = None


class Finding(_Frozen):
    """The evaluation of one rule for one subject.

    Architecture: produced by evidence specialists, accepted or rejected by the
    Finding validator, aggregated by the Policy Engine, stored in the audit ledger.
    The invariants below are the structural minimum; the validator additionally
    checks references, scope and pinned identifiers against the case.
    """

    finding_id: str
    policy_id: str
    policy_version: str
    case_id: str
    revision: int
    rule_id: str
    subject_id: str
    status: Status
    rationale: str
    evidence: tuple[EvidenceRef, ...] = ()
    inspected_scope: tuple[str, ...] = ()
    quantities: tuple[Quantity, ...] = ()
    requested_evidence: tuple[str, ...] = ()
    task_id: str | None = None
    agent: str | None = None

    @model_validator(mode="after")
    def _evidence_backed(self) -> Self:
        # N/A must be *established*, so an inspected-but-empty scope is not enough.
        if self.status is Status.NOT_APPLICABLE and not self.evidence:
            raise ValueError("NOT_APPLICABLE requires evidence establishing non-applicability")
        # A determination needs either something seen or a record of where we looked.
        if self.status in (Status.PASS, Status.FAIL) and not (
            self.evidence or self.inspected_scope
        ):
            raise ValueError(f"{self.status} requires evidence references or inspected scope")
        return self


# ======================================================================================= workflow


class Obligation(_Frozen):
    """A (rule, subject) pair that must be resolved before the case can finalize.

    Architecture: "Manifest/Obligation". Registered by the Workflow and case state
    manager from the Intake manifest and policy; only the manager may close one.
    """

    rule_id: str
    subject_id: str
    evidence: tuple[EvidenceRef, ...] = ()
    prerequisites: tuple[str, ...] = ()


class InvestigationTask(_Frozen):
    """A unit of work for one specialist.

    Architecture: proposed by the Case Supervisor, validated and dispatched by the
    Workflow manager, which resolves `capability` to an implementation through the
    Capability registry. The Supervisor never names an agent directly.
    """

    task_id: str
    capability: str
    rule_ids: tuple[str, ...]
    subject_ids: tuple[str, ...] = ()
    question: str
    source_scope: tuple[str, ...] = ()
    prerequisites: tuple[str, ...] = ()
    attempt: int = 1


class RuleOutcome(_Frozen):
    """One rule's aggregate result inside a DecisionProposal.

    Failed and unknown subjects are kept separately and in full: a rule that
    aggregates to FAIL still reports its unresolved subjects, and a PENDING rule
    still reports failures already confirmed. `notes` records any engine
    reclassification (e.g. a disallowed NOT_APPLICABLE treated as UNKNOWN).
    """

    rule_id: str
    tier_id: str
    status: RuleStatus
    failed_subjects: tuple[str, ...] = ()
    unknown_subjects: tuple[str, ...] = ()
    pending_subjects: tuple[str, ...] = ()
    finding_ids: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


class UnresolvedQuestion(_Frozen):
    """An UNKNOWN subject and the evidence that would resolve it, for the reviewer.

    `requested_evidence` originates from a specialist and is untrusted display text.
    """

    rule_id: str
    subject_id: str
    finding_id: str | None
    requested_evidence: tuple[str, ...] = ()


class PrecedentSource(StrEnum):
    """Who settled a past decision. A reviewer's decision outranks the system's."""

    SYSTEM = "SYSTEM"
    REVIEWER = "REVIEWER"


class PrecedentMatch(_Frozen):
    """A past decision retrieved for a new case because its facts are similar.

    Architecture: produced by the precedent search (roboguard.precedents), given to the
    Policy Engine before it decides, embedded in the DecisionProposal and shown to the
    reviewer. `description` and `reason` are display text only: no agent reads them.
    """

    precedent_id: int
    review_id: str
    case_id: str
    source: PrecedentSource
    assessment: str
    highest_tier: str | None
    rule_ids: tuple[str, ...] = Field(description="rules that failed in the past decision")
    reason: str
    description: str
    similarity: float = Field(description="cosine similarity to the new case, 0 to 1")


class DecisionProposal(_Frozen):
    """The Policy Engine's proposed disposition for one case revision.

    Architecture: produced only by the Policy Engine, recorded by the Action Service,
    shown to the Human reviewer. Embeds the full CaseContext so an approval binds to
    the exact policy text and evidence snapshot. An approval binds to digest(); any
    content change invalidates it.
    """

    decision_id: str
    created_at: datetime
    context: CaseContext
    assessment: Assessment
    rule_outcomes: dict[str, RuleOutcome]
    highest_tier: str | None
    primary_action: str
    requires_human_review: bool
    review_reasons: tuple[str, ...] = ()
    unresolved_questions: tuple[UnresolvedQuestion, ...] = ()
    precedents_used: tuple[PrecedentMatch, ...] = ()

    def digest(self) -> str:
        """Canonical content hash. Excludes decision_id and created_at, which do not
        change what is being approved, so a recomputation yields the same digest."""
        body = self.model_dump(mode="json", exclude={"decision_id", "created_at"})
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()
