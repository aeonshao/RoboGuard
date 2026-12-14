"""Review persistence: schema, engine setup and the repository.

SQLite locally; on Postgres (Supabase) all tables live in their own "roboguard" schema.
The repository is the only code that reads or writes these tables; agents have no
database access. Writes come from the review service and the Action Service (decisions,
review tasks, audit events, precedents); reads serve the UI and precedent search.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Engine,
    ForeignKey,
    Integer,
    String,
    Text,
    and_,
    create_engine,
    event,
    func,
    select,
    text,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from roboguard.contracts import CaseContext, DecisionProposal, PrecedentMatch, PrecedentSource
from roboguard.precedents import PrecedentRecord, rank_precedents
from roboguard.state import ReviewState

# ========================================================================================= schema


class Base(DeclarativeBase):
    pass


class SubmissionRow(Base):
    """A submission uploaded through the UI (dataset cases are not copied here)."""

    __tablename__ = "submissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    row: Mapped[dict] = mapped_column(JSON)  # {"id", "revision", "content"}, as ingested
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReviewRow(Base):
    __tablename__ = "reviews"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    policy_id: Mapped[str] = mapped_column(String(128))
    policy_version: Mapped[str] = mapped_column(String(32))
    policy_sha256: Mapped[str] = mapped_column(String(64))
    evidence_snapshot_id: Mapped[str] = mapped_column(String(64))
    reference_date: Mapped[date] = mapped_column(Date)
    model: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), index=True)  # RUNNING | COMPLETED | FAILED
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assessment: Mapped[str | None] = mapped_column(String(32))
    highest_tier: Mapped[str | None] = mapped_column(String(16))
    primary_action: Mapped[str | None] = mapped_column(String(64))
    requires_human_review: Mapped[bool | None] = mapped_column(Boolean)
    decision_digest: Mapped[str | None] = mapped_column(String(64))
    decision: Mapped[dict | None] = mapped_column(JSON)
    halted_reason: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    model_calls: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)


class FindingRow(Base):
    """Every accepted finding of a review; is_current marks those the decision used."""

    __tablename__ = "findings"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), index=True)
    finding_id: Mapped[str] = mapped_column(String(256))
    rule_id: Mapped[str] = mapped_column(String(32))
    subject_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    agent: Mapped[str | None] = mapped_column(String(64))
    is_current: Mapped[bool] = mapped_column(Boolean)
    finding: Mapped[dict] = mapped_column(JSON)


class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    record: Mapped[dict] = mapped_column(JSON)


class TrajectoryRow(Base):
    __tablename__ = "trajectory"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    round: Mapped[int] = mapped_column(Integer)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(128))
    detail: Mapped[str] = mapped_column(Text, default="")


class ReviewTaskRow(Base):
    """Human review queue entry, opened by the Action Service."""

    __tablename__ = "review_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), unique=True)
    decision_digest: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))  # OPEN (approval workflow: FP4)
    reasons: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PrecedentRow(Base):
    """A past decision kept for retrieval: one row per system decision and per reviewer
    decision. Rows are inserted, never updated, so a reviewer's correction sits next to the
    system decision it replaced."""

    __tablename__ = "precedents"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), index=True)
    case_id: Mapped[str] = mapped_column(String(64))
    policy_id: Mapped[str] = mapped_column(String(128))
    policy_version: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16))  # SYSTEM | REVIEWER
    assessment: Mapped[str] = mapped_column(String(32))
    highest_tier: Mapped[str | None] = mapped_column(String(16))
    rule_ids: Mapped[list] = mapped_column(JSON)  # rules that failed
    reason: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    # Vectors are only compared with vectors from the same model, so the model is stored too.
    embedding: Mapped[list | None] = mapped_column(JSON)
    embedding_model: Mapped[str] = mapped_column(String(128))
    actor: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PlanRoundRow(Base):
    """How well each Supervisor plan covered the required work (reliability tracking)."""

    __tablename__ = "plan_rounds"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), index=True)
    round: Mapped[int] = mapped_column(Integer)
    stats: Mapped[dict] = mapped_column(JSON)


class ExternalSnapshotRow(Base):
    """A live external retrieval, kept so citations to it still resolve after a restart."""

    __tablename__ = "external_snapshots"

    source_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    record: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CaseActionRow(Base):
    """The case status change a decision caused. Applied automatically when the decision
    needs no human review; otherwise only after a reviewer approves the exact decision."""

    __tablename__ = "case_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), unique=True)
    action: Mapped[str] = mapped_column(String(64))
    applied_by: Mapped[str] = mapped_column(String(64))  # action_service or a reviewer
    decision_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OverrideRow(Base):
    """A reviewer's rejection of a decision: their note, the outcome they consider correct,
    the rules they reopened, and the re-run it started."""

    __tablename__ = "overrides"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str] = mapped_column(ForeignKey("reviews.id"), unique=True)
    reviewer: Mapped[str] = mapped_column(String(64))
    note: Mapped[str] = mapped_column(Text)
    corrected_assessment: Mapped[str] = mapped_column(String(32))
    corrected_tier: Mapped[str | None] = mapped_column(String(16))
    corrected_rule_ids: Mapped[list] = mapped_column(JSON)  # rules the reviewer says fail
    reopened_rule_ids: Mapped[list] = mapped_column(JSON)
    decision_digest: Mapped[str] = mapped_column(String(64))
    rerun_review_id: Mapped[str | None] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuditEventRow(Base):
    """Append-only ledger. Rows are inserted, never updated or deleted."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[str | None] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ========================================================================================= engine

POSTGRES_SCHEMA = "roboguard"


def normalize_url(url: str) -> str:
    """Use the psycopg 3 driver for plain postgres:// / postgresql:// URLs."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def make_engine(url: str, *, schema: str = POSTGRES_SCHEMA) -> Engine:
    url = normalize_url(url)
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        if parsed.database and parsed.database != ":memory:":
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _foreign_keys(dbapi_conn, _):  # SQLite enforces foreign keys only when asked
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

        return engine
    engine = create_engine(url, pool_pre_ping=True).execution_options(
        schema_translate_map={None: schema}
    )
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    return engine


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)


# ===================================================================================== repository

RUNNING, COMPLETED, FAILED = "RUNNING", "COMPLETED", "FAILED"
# Review-workflow states of a completed review.
AWAITING_APPROVAL, APPLIED, APPROVED, REJECTED = (
    "AWAITING_APPROVAL",
    "APPLIED",
    "APPROVED",
    "REJECTED",
)
SYSTEM_ACTOR = "action_service"  # applies status changes that need no approval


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
    workflow: str | None = None  # AWAITING_APPROVAL | APPLIED | APPROVED | REJECTED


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
    planning: list[dict[str, Any]] = []  # one PlanStats per Supervisor round
    applied_action: dict[str, Any] | None = None
    override: dict[str, Any] | None = None  # this review was rejected
    rerun_of: dict[str, Any] | None = None  # this review re-ran a rejected one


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
                PlanRoundRow(review_id=review_id, round=p.round, stats=p.model_dump(mode="json"))
                for p in state.get("planning", [])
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
        """Atomically: complete the review with its decision; either open a human review
        task (the decision requires one) or apply its status change at once; save the
        decision as a precedent; append the given audit events."""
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
            else:
                s.add(self._action(review_id, decision.primary_action, actor, digest))
            if precedent is not None:
                s.add(self._precedent_row(precedent))
            s.add_all(self._event(review_id, kind, actor, payload) for kind, payload in events)

    def approve(
        self, review_id: str, digest: str, *, reviewer: str, events: list[tuple[str, dict]]
    ) -> bool:
        """Approve an open review task for exactly this decision digest and apply its status
        change. False if there is no open task for that digest (already resolved, or the
        reviewer saw an outdated decision). The conditional update makes this race-free."""
        with Session(self.engine) as s, s.begin():
            changed = s.execute(
                update(ReviewTaskRow)
                .where(
                    ReviewTaskRow.review_id == review_id,
                    ReviewTaskRow.status == "OPEN",
                    ReviewTaskRow.decision_digest == digest,
                )
                .values(status="APPROVED")
            ).rowcount
            if changed != 1:
                return False
            action = s.get(ReviewRow, review_id).primary_action
            s.add(self._action(review_id, action, reviewer, digest))
            s.add_all(self._event(review_id, kind, reviewer, p) for kind, p in events)
        return True

    def record_override(
        self,
        review_id: str,
        digest: str,
        *,
        reviewer: str,
        note: str,
        corrected_assessment: str,
        corrected_tier: str | None,
        corrected_rule_ids: list[str],
        reopened_rule_ids: list[str],
        events: list[tuple[str, dict]],
    ) -> int | None:
        """Record a reviewer's rejection of the decision with this digest and close its open
        review task. None if the review was already overridden or the digest is outdated."""
        with Session(self.engine) as s, s.begin():
            row = s.get(ReviewRow, review_id)
            already = s.scalars(select(OverrideRow).where(OverrideRow.review_id == review_id))
            if row is None or row.decision_digest != digest or already.first() is not None:
                return None
            s.execute(
                update(ReviewTaskRow)
                .where(ReviewTaskRow.review_id == review_id, ReviewTaskRow.status == "OPEN")
                .values(status="REJECTED")
            )
            override = OverrideRow(
                review_id=review_id,
                reviewer=reviewer,
                note=note,
                corrected_assessment=corrected_assessment,
                corrected_tier=corrected_tier,
                corrected_rule_ids=corrected_rule_ids,
                reopened_rule_ids=reopened_rule_ids,
                decision_digest=digest,
                created_at=_now(),
            )
            s.add(override)
            s.add_all(self._event(review_id, kind, reviewer, p) for kind, p in events)
            s.flush()
            return override.id

    def save_snapshot(self, record: dict[str, Any]) -> None:
        with Session(self.engine) as s, s.begin():
            if s.get(ExternalSnapshotRow, record["source_id"]) is None:
                s.add(
                    ExternalSnapshotRow(
                        source_id=record["source_id"], record=record, created_at=_now()
                    )
                )

    def snapshots(self) -> list[dict[str, Any]]:
        with Session(self.engine) as s:
            return [r.record for r in s.scalars(select(ExternalSnapshotRow))]

    def link_rerun(self, override_id: int, rerun_review_id: str) -> None:
        with Session(self.engine) as s, s.begin():
            s.get(OverrideRow, override_id).rerun_review_id = rerun_review_id

    @staticmethod
    def _action(review_id: str, action: str, applied_by: str, digest: str) -> CaseActionRow:
        return CaseActionRow(
            review_id=review_id,
            action=action,
            applied_by=applied_by,
            decision_digest=digest,
            created_at=_now(),
        )

    def _workflow(self, s: Session, ids: list[str]) -> dict[str, str]:
        """Review-workflow state of each completed review, in three queries."""
        overridden = set(
            s.scalars(select(OverrideRow.review_id).where(OverrideRow.review_id.in_(ids)))
        )
        actions = {
            a.review_id: a.applied_by
            for a in s.scalars(select(CaseActionRow).where(CaseActionRow.review_id.in_(ids)))
        }
        open_tasks = set(
            s.scalars(
                select(ReviewTaskRow.review_id).where(
                    ReviewTaskRow.review_id.in_(ids), ReviewTaskRow.status == "OPEN"
                )
            )
        )
        states = {}
        for rid in ids:
            if rid in overridden:
                states[rid] = REJECTED
            elif rid in actions:
                states[rid] = APPLIED if actions[rid] == SYSTEM_ACTOR else APPROVED
            elif rid in open_tasks:
                states[rid] = AWAITING_APPROVAL
        return states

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
        return record

    # ======================================================================== reads

    def list_reviews(self, limit: int = 100, case_id: str | None = None) -> list[ReviewSummary]:
        query = select(ReviewRow).order_by(ReviewRow.started_at.desc()).limit(limit)
        if case_id:
            query = query.where(ReviewRow.case_id == case_id)
        with Session(self.engine) as s:
            return self._summaries(s, list(s.scalars(query)))

    def latest_reviews(self) -> list[ReviewSummary]:
        """The most recent review of every (case, revision), however many reviews exist.

        Used by the case queue. After a rejection the re-run is the most recent review.
        """
        newest = (
            select(
                ReviewRow.case_id,
                ReviewRow.revision,
                func.max(ReviewRow.started_at).label("started_at"),
            )
            .group_by(ReviewRow.case_id, ReviewRow.revision)
            .subquery()
        )
        query = select(ReviewRow).join(
            newest,
            and_(
                ReviewRow.case_id == newest.c.case_id,
                ReviewRow.revision == newest.c.revision,
                ReviewRow.started_at == newest.c.started_at,
            ),
        )
        with Session(self.engine) as s:
            return self._summaries(s, list(s.scalars(query)))

    def _summaries(self, s: Session, rows: list[ReviewRow]) -> list[ReviewSummary]:
        states = self._workflow(s, [r.id for r in rows])
        return [
            ReviewSummary.model_validate(r).model_copy(update={"workflow": states.get(r.id)})
            for r in rows
        ]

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
            action = s.scalars(
                select(CaseActionRow).where(CaseActionRow.review_id == review_id)
            ).first()
            override = s.scalars(
                select(OverrideRow).where(OverrideRow.review_id == review_id)
            ).first()
            rerun_of = s.scalars(
                select(OverrideRow).where(OverrideRow.rerun_review_id == review_id)
            ).first()
            workflow = self._workflow(s, [review_id]).get(review_id)
            planning = [
                p.stats
                for p in s.scalars(
                    select(PlanRoundRow)
                    .where(PlanRoundRow.review_id == review_id)
                    .order_by(PlanRoundRow.round)
                )
            ]
            return ReviewDetail(
                summary=ReviewSummary.model_validate(row).model_copy(update={"workflow": workflow}),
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
                planning=planning,
                review_task=(
                    {
                        "status": review_task.status,
                        "reasons": review_task.reasons,
                        "created_at": review_task.created_at.isoformat(),
                    }
                    if review_task
                    else None
                ),  # fmt: skip
                applied_action=(
                    {
                        "action": action.action,
                        "applied_by": action.applied_by,
                        "created_at": action.created_at.isoformat(),
                    }
                    if action
                    else None
                ),  # fmt: skip
                override=_override_dict(override),
                rerun_of=(
                    {
                        "review_id": rerun_of.review_id,
                        "reviewer": rerun_of.reviewer,
                        "note": rerun_of.note,
                        "reopened_rule_ids": rerun_of.reopened_rule_ids,
                    }
                    if rerun_of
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


def _override_dict(row: OverrideRow | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "reviewer": row.reviewer,
        "note": row.note,
        "corrected_assessment": row.corrected_assessment,
        "corrected_tier": row.corrected_tier,
        "corrected_rule_ids": row.corrected_rule_ids,
        "reopened_rule_ids": row.reopened_rule_ids,
        "rerun_review_id": row.rerun_review_id,
        "created_at": row.created_at.isoformat(),
    }
