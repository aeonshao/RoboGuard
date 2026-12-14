"""The reviewer's case queue: every case with the status of its latest review.

Pure functions over case keys and review summaries, so the queue logic is testable without
Streamlit or a database. The Streamlit page that shows it is views.queue_page.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from roboguard.database import (
    APPLIED,
    APPROVED,
    AWAITING_APPROVAL,
    COMPLETED,
    FAILED,
    REJECTED,
    RUNNING,
    ReviewSummary,
)

CaseKey = tuple[str, int]

# Queue statuses, in the order the queue lists them: work for the reviewer comes first.
AWAITING = "Awaiting approval"
NOT_REVIEWED = "Not reviewed"
IN_PROGRESS = "Running"
REVIEW_FAILED = "Failed"
REJECTED_STATUS = "Rejected"
APPROVED_STATUS = "Approved"
CLOSED = "Closed (no approval needed)"
DECIDED = "Decided"
STATUS_ORDER = (
    AWAITING,
    NOT_REVIEWED,
    IN_PROGRESS,
    REVIEW_FAILED,
    REJECTED_STATUS,
    APPROVED_STATUS,
    CLOSED,
    DECIDED,
)

_WORKFLOW_STATUS = {
    AWAITING_APPROVAL: AWAITING,
    REJECTED: REJECTED_STATUS,
    APPROVED: APPROVED_STATUS,
    APPLIED: CLOSED,
}


@dataclass(frozen=True)
class QueueRow:
    key: CaseKey
    name: str
    status: str
    review: ReviewSummary | None  # the latest review of this case revision, if any

    @property
    def case_id(self) -> str:
        return self.key[0]

    @property
    def last_reviewed(self) -> datetime | None:
        return self.review.started_at if self.review else None


def queue_status(review: ReviewSummary | None) -> str:
    """The queue status a case shows, from its latest review."""
    if review is None:
        return NOT_REVIEWED
    if review.status == RUNNING:
        return IN_PROGRESS
    if review.status == FAILED:
        return REVIEW_FAILED
    if review.status == COMPLETED:
        return _WORKFLOW_STATUS.get(review.workflow, DECIDED)
    return DECIDED


def latest_reviews(reviews: Iterable[ReviewSummary]) -> dict[CaseKey, ReviewSummary]:
    """The most recent review of each (case, revision). After a rejection, that is the re-run.

    The database query already returns one review per case; this also settles the rare tie
    where two reviews of a case share a start time, so each case appears exactly once.
    """
    latest: dict[CaseKey, ReviewSummary] = {}
    for r in reviews:
        key = (r.case_id, r.revision)
        if key not in latest or r.started_at > latest[key].started_at:
            latest[key] = r
    return latest


def build_queue(
    keys: Iterable[CaseKey],
    reviews: Iterable[ReviewSummary],
    name_of: Callable[[CaseKey], str],
) -> list[QueueRow]:
    """One row per case revision, ordered by status (reviewer work first), then case ID."""
    latest = latest_reviews(reviews)
    rows = [
        QueueRow(key, name_of(key), queue_status(latest.get(key)), latest.get(key)) for key in keys
    ]
    rank = {status: i for i, status in enumerate(STATUS_ORDER)}
    return sorted(rows, key=lambda r: (rank[r.status], r.key))


def status_counts(rows: Iterable[QueueRow]) -> dict[str, int]:
    """How many cases are in each status, in queue order, leaving out empty statuses."""
    counts = dict.fromkeys(STATUS_ORDER, 0)
    for r in rows:
        counts[r.status] += 1
    return {status: n for status, n in counts.items() if n}
