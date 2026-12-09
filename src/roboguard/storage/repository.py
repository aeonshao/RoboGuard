"""Review repository: the only code that reads or writes RoboGuard tables.

Architecture placement: "Persistent repositories". Writes come from the review service
(run lifecycle) and the Action Service (decisions, review tasks, audit events, precedents).
Reads serve the reviewer UI and precedent search. Every write is one transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from roboguard.contracts import CaseContext, DecisionProposal, PrecedentMatch, PrecedentSource
from roboguard.precedents import PrecedentRecord, rank_precedents
from roboguard.storage.models import (
    AuditEventRow,
    FindingRow,
    PrecedentRow,
    ReviewRow,
    ReviewTaskRow,
    SubmissionRow,
    TaskRow,
    TrajectoryRow,
)
from roboguard.workflow.state import ReviewState

RUNNING, COMPLETED, FAILED = "RUNNING", "COMPLETED", "FAILED"


def _now() -> datetime:
    return datetime.now(UTC)


class ReviewSummary(BaseModel):
    """One row of the review history list."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: str
    case_id: str
    revision: int
    status: str
    model: str
    started_at: datetime
    finished_at: datetime | None
    assessment: str | None
    highest_tier: str | None
    primary_action: str | None
    requires_human_review: bool | None


class ReviewDetail(BaseModel):
    """Everything the UI shows for one review."""

    model_config = ConfigDict(frozen=True)

    summary: ReviewSummary
    policy: str
    reference_date: str
    decision: dict[str, Any] | None
    decision_digest: str | None
    halted_reason: str | None
    error: str | None
    usage: dict[str, int]
    findings: list[dict[str, Any]]  # current findings only, as Finding JSON
    trajectory: list[dict[str, Any]]
    tasks: list[dict[str, Any]]
    review_task: dict[str, Any] | None


class ReviewRepository:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    # ======================================================================== submissions

    def save_submission(self, row: dict[str, Any], sha256: str) -> None:
        with Session(self.engine) as s, s.begin():
            s.add(
                SubmissionRow(
                    case_id=row["id"],
                    revision=row["revision"],
                    sha256=sha256,
                    row=row,
                    submitted_at=_now(),
                )
            )

    def submissions(self) -> list[dict[str, Any]]:
        with Session(self.engine) as s:
            return [r.row for r in s.scalars(select(SubmissionRow).order_by(SubmissionRow.id))]

    # ======================================================================== review lifecycle

    def start_review(self, review_id: str, context: CaseContext, model: str) -> None:
        with Session(self.engine) as s, s.begin():
            s.add(
                ReviewRow(
                    id=review_id,
                    case_id=context.case_id,
                    revision=context.revision,
                    policy_id=context.policy_id,
                    policy_version=context.policy_version,
                    policy_sha256=context.policy_sha256,
                    evidence_snapshot_id=context.evidence_snapshot_id,
                    reference_date=context.reference_date,
                    model=model,
                    status=RUNNING,
                    started_at=_now(),
                )
            )

    def fail_review(self, review_id: str, error: str) -> None:
        with Session(self.engine) as s, s.begin():
            row = s.get(ReviewRow, review_id)
            row.status, row.error, row.finished_at = FAILED, error, _now()

    def complete_review(self, review_id: str, state: ReviewState) -> None:
        """Persist the full run record. The decision itself is recorded by the Action
        Service (record_decision), which verifies it first."""
        current = set(state["current"].values())
        with Session(self.engine) as s, s.begin():
            row = s.get(ReviewRow, review_id)
            row.halted_reason = state.get("halted_reason")
            row.model_calls = sum(t.model_calls for t in state["tasks"])
            row.tool_calls = sum(t.tool_calls for t in state["tasks"])
            row.tokens = sum(t.tokens for t in state["tasks"])
            s.add_all(
                FindingRow(
                    review_id=review_id,
                    finding_id=f.finding_id,
                    rule_id=f.rule_id,
                    subject_id=f.subject_id,
                    status=f.status.value,
                    agent=f.agent,
                    is_current=f.finding_id in current,
                    finding=f.model_dump(mode="json"),
                )
                for f in state["findings"].values()
            )
            s.add_all(
                TaskRow(review_id=review_id, seq=i, record=t.model_dump(mode="json"))
                for i, t in enumerate(state["tasks"])
            )
            s.add_all(
                TrajectoryRow(
                    review_id=review_id,
                    seq=i,
                    round=e.round,
                    actor=e.actor,
                    action=e.action,
                    detail=e.detail,
                )
                for i, e in enumerate(state["trajectory"])
            )

    # ======================================================================== Action Service writes

    def record_decision(
        self,
        review_id: str,
        decision: DecisionProposal,
        digest: str,
        *,
        actor: str,
        events: list[tuple[str, dict]],
        precedent: PrecedentRecord | None = None,
    ) -> None:
        """Atomically: complete the review with its decision, open a human review task if
        the decision requires one, save the decision as a precedent, and append the given
        audit events."""
        with Session(self.engine) as s, s.begin():
            row = s.get(ReviewRow, review_id)
            row.status, row.finished_at = COMPLETED, _now()
            row.assessment = decision.assessment.value
            row.highest_tier = decision.highest_tier
            row.primary_action = decision.primary_action
            row.requires_human_review = decision.requires_human_review
            row.decision = decision.model_dump(mode="json")
            row.decision_digest = digest
            if decision.requires_human_review:
                s.add(
                    ReviewTaskRow(
                        review_id=review_id,
                        decision_digest=digest,
                        status="OPEN",
                        reasons=list(decision.review_reasons),
                        created_at=_now(),
                    )
                )
            if precedent is not None:
                s.add(self._precedent_row(precedent))
            s.add_all(self._event(review_id, kind, actor, payload) for kind, payload in events)

    def append_event(self, review_id: str | None, kind: str, actor: str, payload: dict) -> None:
        with Session(self.engine) as s, s.begin():
            s.add(self._event(review_id, kind, actor, payload))

    @staticmethod
    def _event(review_id: str | None, kind: str, actor: str, payload: dict) -> AuditEventRow:
        return AuditEventRow(
            review_id=review_id, kind=kind, actor=actor, payload=payload, created_at=_now()
        )

    # ======================================================================== precedents

    @staticmethod
    def _precedent_row(record: PrecedentRecord) -> PrecedentRow:
        return PrecedentRow(
            review_id=record.review_id,
            case_id=record.case_id,
            policy_id=record.policy_id,
            policy_version=record.policy_version,
            source=record.source.value,
            assessment=record.assessment,
            highest_tier=record.highest_tier,
            rule_ids=list(record.rule_ids),
            reason=record.reason,
            description=record.description,
            embedding=record.embedding,
            embedding_model=record.embedding_model,
            actor=record.actor,
            created_at=_now(),
        )

    @staticmethod
    def _precedent_record(row: PrecedentRow) -> PrecedentRecord:
        return PrecedentRecord(
            review_id=row.review_id,
            case_id=row.case_id,
            policy_id=row.policy_id,
            policy_version=row.policy_version,
            source=PrecedentSource(row.source),
            assessment=row.assessment,
            highest_tier=row.highest_tier,
            rule_ids=tuple(row.rule_ids),
            reason=row.reason,
            description=row.description,
            embedding=row.embedding,
            embedding_model=row.embedding_model,
            actor=row.actor,
        )

    def save_precedent(self, record: PrecedentRecord) -> None:
        with Session(self.engine) as s, s.begin():
            s.add(self._precedent_row(record))

    def search_precedents(
        self,
        vector: list[float],
        *,
        policy_id: str,
        policy_version: str,
        embedding_model: str,
        top_k: int,
        min_similarity: float,
    ) -> list[PrecedentMatch]:
        """Past decisions under the same policy whose description is most similar to
        `vector`. Only vectors from the same embedding model are compared."""
        query = (
            select(PrecedentRow)
            .where(
                PrecedentRow.policy_id == policy_id,
                PrecedentRow.policy_version == policy_version,
                PrecedentRow.embedding_model == embedding_model,
            )
            .order_by(PrecedentRow.id)
        )
        with Session(self.engine) as s:
            candidates = [(row.id, self._precedent_record(row)) for row in s.scalars(query)]
        return rank_precedents(vector, candidates, top_k=top_k, min_similarity=min_similarity)

    def record_reviewer_decision(
        self,
        review_id: str,
        *,
        assessment: str,
        highest_tier: str | None,
        rule_ids: list[str],
        reason: str,
        reviewer: str,
    ) -> PrecedentRecord:
        """Save a reviewer's final outcome for a review as a reviewer precedent.

        This is the one call the approval workflow makes. Call it when a reviewer approves
        (the system's outcome, with their reason) or rejects and picks another outcome.
        The case description and embedding are copied from the review's system precedent,
        so the reviewer's decision is found by the same similarity search.
        """
        with Session(self.engine) as s, s.begin():
            system_row = s.scalars(
                select(PrecedentRow)
                .where(
                    PrecedentRow.review_id == review_id,
                    PrecedentRow.source == PrecedentSource.SYSTEM.value,
                )
                .order_by(PrecedentRow.id.desc())
            ).first()
            if system_row is None:
                raise LookupError(f"review {review_id!r} has no recorded decision to review")
            record = PrecedentRecord(
                review_id=review_id,
                case_id=system_row.case_id,
                policy_id=system_row.policy_id,
                policy_version=system_row.policy_version,
                source=PrecedentSource.REVIEWER,
                assessment=assessment,
                highest_tier=highest_tier,
                rule_ids=tuple(sorted(rule_ids)),
                reason=reason,
                description=system_row.description,
                embedding=system_row.embedding,
                embedding_model=system_row.embedding_model,
                actor=reviewer,
            )
            s.add(self._precedent_row(record))
            s.add(
                self._event(
                    review_id,
                    "REVIEWER_PRECEDENT_RECORDED",
                    reviewer,
                    {
                        "assessment": assessment,
                        "highest_tier": highest_tier,
                        "rule_ids": list(record.rule_ids),
                        "reason": reason,
                    },
                )
            )
        return record

    # ======================================================================== reads

    def list_reviews(self, limit: int = 100, case_id: str | None = None) -> list[ReviewSummary]:
        query = select(ReviewRow).order_by(ReviewRow.started_at.desc()).limit(limit)
        if case_id:
            query = query.where(ReviewRow.case_id == case_id)
        with Session(self.engine) as s:
            return [ReviewSummary.model_validate(r) for r in s.scalars(query)]

    def get_review(self, review_id: str) -> ReviewDetail | None:
        with Session(self.engine) as s:
            row = s.get(ReviewRow, review_id)
            if row is None:
                return None
            findings = s.scalars(
                select(FindingRow)
                .where(FindingRow.review_id == review_id, FindingRow.is_current)
                .order_by(FindingRow.rule_id, FindingRow.subject_id)
            )
            trajectory = s.scalars(
                select(TrajectoryRow)
                .where(TrajectoryRow.review_id == review_id)
                .order_by(TrajectoryRow.seq)
            )
            tasks = s.scalars(
                select(TaskRow).where(TaskRow.review_id == review_id).order_by(TaskRow.seq)
            )
            review_task = s.scalars(
                select(ReviewTaskRow).where(ReviewTaskRow.review_id == review_id)
            ).first()
            return ReviewDetail(
                summary=ReviewSummary.model_validate(row),
                policy=f"{row.policy_id} {row.policy_version}",
                reference_date=row.reference_date.isoformat(),
                decision=row.decision,
                decision_digest=row.decision_digest,
                halted_reason=row.halted_reason,
                error=row.error,
                usage={
                    "model_calls": row.model_calls,
                    "tool_calls": row.tool_calls,
                    "tokens": row.tokens,
                },
                findings=[f.finding for f in findings],
                trajectory=[
                    {"round": t.round, "actor": t.actor, "action": t.action, "detail": t.detail}
                    for t in trajectory
                ],
                tasks=[t.record for t in tasks],
                review_task=(
                    {
                        "status": review_task.status,
                        "reasons": review_task.reasons,
                        "created_at": review_task.created_at.isoformat(),
                    }
                    if review_task
                    else None
                ),  # fmt: skip
            )

    def events(self, review_id: str) -> list[dict[str, Any]]:
        with Session(self.engine) as s:
            rows = s.scalars(
                select(AuditEventRow)
                .where(AuditEventRow.review_id == review_id)
                .order_by(AuditEventRow.id)
            )
            return [{"kind": r.kind, "actor": r.actor, "payload": r.payload} for r in rows]
