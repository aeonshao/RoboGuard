"""Workflow state: everything the manager tracks for one review run.

Architecture placement: "Workflow and case state manager". All values are serializable so
the state can be checkpointed (LangGraph) and stored as the run's audit trail.
"""

from __future__ import annotations

from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict

from roboguard.contracts import (
    CaseContext,
    DecisionProposal,
    Finding,
    InvestigationTask,
    Obligation,
    PrecedentMatch,
)
from roboguard.evidence.subjects import Subject
from roboguard.specialists.runner import Rejection
from roboguard.specialists.schemas import RuleApplicability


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
    the Adjudicator may rely on; they contain no raw artifact text.
    """

    conflict_id: str
    kind: ConflictKind
    rule_id: str
    subject_id: str
    finding_id: str
    related_finding_ids: tuple[str, ...] = ()
    facts: tuple[str, ...] = ()


class ReviewState(TypedDict, total=False):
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
    embedding_model: str
    precedents: list[PrecedentMatch]
    decision: DecisionProposal | None
