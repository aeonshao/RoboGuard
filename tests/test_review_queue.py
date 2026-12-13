"""Case queue: status of each case from its latest review, ordering and counts."""

from datetime import UTC, datetime, timedelta

from roboguard.database import ReviewSummary
from roboguard.review_queue import (
    APPROVED_STATUS,
    AWAITING,
    CLOSED,
    IN_PROGRESS,
    NOT_REVIEWED,
    REJECTED_STATUS,
    REVIEW_FAILED,
    build_queue,
    latest_reviews,
    queue_status,
    status_counts,
)

T0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def review(case, *, status="COMPLETED", workflow=None, minutes=0, rev=2, rid=None):
    return ReviewSummary(
        id=rid or f"{case}-{minutes}",
        case_id=case,
        revision=rev,
        status=status,
        model="m",
        started_at=T0 + timedelta(minutes=minutes),
        finished_at=None,
        assessment="VIOLATIONS_FOUND",
        highest_tier="T3",
        primary_action="ENGINEERING_REVIEW",
        requires_human_review=True,
        workflow=workflow,
    )


def test_queue_status_follows_the_latest_review():
    assert queue_status(None) == NOT_REVIEWED
    assert queue_status(review("c", status="RUNNING")) == IN_PROGRESS
    assert queue_status(review("c", status="FAILED")) == REVIEW_FAILED
    assert queue_status(review("c", workflow="AWAITING_APPROVAL")) == AWAITING
    assert queue_status(review("c", workflow="APPROVED")) == APPROVED_STATUS
    assert queue_status(review("c", workflow="REJECTED")) == REJECTED_STATUS
    assert queue_status(review("c", workflow="APPLIED")) == CLOSED


def test_latest_review_wins_so_a_rerun_replaces_the_rejected_review():
    rejected = review("case-1", workflow="REJECTED", minutes=0)
    rerun = review("case-1", workflow="AWAITING_APPROVAL", minutes=5)
    assert latest_reviews([rerun, rejected])[("case-1", 2)] is rerun
    assert latest_reviews([rejected, rerun])[("case-1", 2)] is rerun


def test_revisions_are_queued_separately():
    old = review("case-1", rev=1, workflow="APPLIED")
    latest = latest_reviews([old])
    assert ("case-1", 1) in latest and ("case-1", 2) not in latest


def test_build_queue_lists_every_case_with_reviewer_work_first():
    keys = [("case-1", 2), ("case-2", 2), ("case-3", 2), ("case-4", 2)]
    reviews = [
        review("case-1", workflow="APPLIED"),
        review("case-3", workflow="AWAITING_APPROVAL"),
        review("case-4", status="FAILED"),
    ]
    rows = build_queue(keys, reviews, name_of=lambda k: f"robot {k[0]}")
    assert [(r.case_id, r.status) for r in rows] == [
        ("case-3", AWAITING),
        ("case-2", NOT_REVIEWED),
        ("case-4", REVIEW_FAILED),
        ("case-1", CLOSED),
    ]
    assert rows[1].review is None and rows[1].last_reviewed is None
    assert rows[0].name == "robot case-3"


def test_reviews_of_cases_not_in_the_store_are_ignored():
    rows = build_queue([("case-1", 2)], [review("gone", workflow="APPLIED")], lambda k: "")
    assert [(r.case_id, r.status) for r in rows] == [("case-1", NOT_REVIEWED)]


def test_status_counts_skip_empty_statuses_and_keep_queue_order():
    rows = build_queue(
        [("a", 2), ("b", 2), ("c", 2)],
        [review("a", workflow="APPLIED"), review("b", workflow="AWAITING_APPROVAL")],
        lambda k: "",
    )
    assert list(status_counts(rows).items()) == [(AWAITING, 1), (NOT_REVIEWED, 1), (CLOSED, 1)]
