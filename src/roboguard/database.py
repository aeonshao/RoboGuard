"""Review persistence: schema, engine setup and the repository.

SQLite locally; on Postgres (Supabase) all tables live in their own "roboguard" schema.
The repository is the only code that reads or writes these tables; agents have no
database access.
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
    create_engine,
    event,
    select,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from roboguard.contracts import CaseContext, DecisionProposal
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
    ) -> None:
        """Atomically: complete the review with its decision, open a human review task if
        the decision requires one, and append the given audit events."""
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
            s.add_all(self._event(review_id, kind, actor, payload) for kind, payload in events)

    def append_event(self, review_id: str | None, kind: str, actor: str, payload: dict) -> None:
        with Session(self.engine) as s, s.begin():
            s.add(self._event(review_id, kind, actor, payload))

    @staticmethod
    def _event(review_id: str | None, kind: str, actor: str, payload: dict) -> AuditEventRow:
        return AuditEventRow(
            review_id=review_id, kind=kind, actor=actor, payload=payload, created_at=_now()
        )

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
