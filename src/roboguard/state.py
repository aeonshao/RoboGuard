"""Workflow state for one review run, plus the audit records shown to reviewers."""

from __future__ import annotations

from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict

from roboguard.contracts import (
    CaseContext,
    DecisionProposal,
    EvidenceRef,
    Finding,
    InvestigationTask,
    Obligation,
    PrecedentMatch,
    Status,
)
from roboguard.evidence import Subject
from roboguard.runner import Rejection
from roboguard.schemas import RuleApplicability


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


def pair_key(rule_id: str, subject_id: str) -> str:
    return f"{rule_id}|{subject_id}"


def current_findings(state: ReviewState) -> list[Finding]:
    """The findings the decision is based on: the current one for each (rule, subject)."""
    return [state["findings"][fid] for fid in state.get("current", {}).values()]


class TrajectoryEvent(_Frozen):
    """One human-readable step of the run, shown to the reviewer."""

    round: int
    actor: str
    action: str
    detail: str = ""


class TaskRecord(_Frozen):
    """A dispatched task and what came of it."""

    round: int
    task: InvestigationTask
    specialist: str
    obligations: tuple[Obligation, ...] = ()
    accepted: tuple[str, ...] = ()  # finding IDs
    rejected: tuple[Rejection, ...] = ()
    error: str | None = None
    model_calls: int = 0
    tool_calls: int = 0
    tokens: int = 0


ConflictKind = Literal["COMPUTED_FACT", "DISQUALIFIED_EVIDENCE", "REVISED_FINDING"]


class Conflict(_Frozen):
    """A disagreement the Adjudicator must resolve for one (rule, subject) pair.

    `facts` are deterministic statements (computed results, prerequisite outcomes) that
    the Adjudicator may rely on; they contain no raw artifact text. For a computed-fact
    conflict, `implied_status` is the status the facts point to and `fact_refs` locate the
    compared fields, so a resolution can rest on the facts themselves.
    """

    conflict_id: str
    kind: ConflictKind
    rule_id: str
    subject_id: str
    finding_id: str
    related_finding_ids: tuple[str, ...] = ()
    facts: tuple[str, ...] = ()
    implied_status: Status | None = None
    fact_refs: tuple[EvidenceRef, ...] = ()


class PlanStats(_Frozen):
    """How well one Supervisor plan covered the required work (for reliability tracking).

    required:   PAIR and OPEN work items that had to be covered this round
    planned:    required items the Supervisor's plan covered
    backfilled: required items the manager had to add as default tasks
    invalid_ids: work IDs in the plan that did not exist
    """

    round: int
    required: int
    planned: int
    backfilled: int
    followups: int
    reopened: int
    invalid_ids: int
    repaired: bool
    failed: bool


class RerunSeed(_Frozen):
    """What a re-run starts from after a reviewer rejects a decision.

    Findings for rules the reviewer did not dispute are kept as they were; the disputed
    rules are reopened, and the reviewer's note guides the Supervisor and specialists.
    """

    previous_review_id: str
    reviewer_note: str
    reopen_rules: tuple[str, ...]
    findings: tuple[Finding, ...]
    pending: tuple[tuple[str, str], ...] = ()  # (rule, subject) pairs still unresolved


class ReviewState(TypedDict, total=False):
    seed: RerunSeed | None  # set only for a re-run after a reviewer rejection
    planning: list[PlanStats]
    reviewer_note: str | None
    unsupported_reason: str | None  # set when the scope check finds the case out of scope
    context: CaseContext
    catalog: list[Subject]
    manifest: list[RuleApplicability]
    obligations: list[Obligation]
    open_rules: list[str]  # applicable or undetermined, subjects not yet established
    findings: dict[str, Finding]  # every accepted finding, by finding_id (audit)
    current: dict[str, str]  # pair_key -> current finding_id
    attempts: dict[str, int]  # pair_key or "rule|*" -> dispatch count
    # planned, not yet dispatched; obligations None = open-rule task (specialist picks subjects)
    queue: list[tuple[InvestigationTask, list[Obligation] | None]]
    tasks: list[TaskRecord]
    conflicts: list[Conflict]  # unresolved
    seen_conflicts: list[str]  # conflict IDs already raised
    round: int
    trajectory: list[TrajectoryEvent]
    halted_reason: str | None
    # precedent search, done just before decide
    case_description: str
    case_embedding: list[float] | None  # None when the embedding call failed
    precedents: list[PrecedentMatch]
    decision: DecisionProposal | None
