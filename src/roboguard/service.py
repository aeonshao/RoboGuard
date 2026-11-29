"""Review service: the application boundary the reviewer UI calls.

Architecture placement: "Submission API and evidence gateway" (accepting uploads) plus run
lifecycle around the Workflow manager and Action Service. It pins a case, runs the review,
persists the run record, has the Action Service verify and record the decision, and
serves past reviews. Agent failures never raise here: they surface as INCOMPLETE or
UNRESOLVED decisions. Only infrastructure failures mark a review FAILED.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from roboguard import config
from roboguard.actions import ActionService
from roboguard.evidence.dataset import case_from_row
from roboguard.evidence.store import CaseKey
from roboguard.storage.repository import ReviewDetail, ReviewRepository, ReviewSummary
from roboguard.workflow.manager import ReviewDeps, pin_case, review_case
from roboguard.workflow.state import TrajectoryEvent

MAX_SUBMISSION_BYTES = 200_000
SUBMISSION_SECTIONS = ("robot", "deployment_plan", "claims", "cited_reports", "incident_record")
UPLOAD_PREFIX = "upload-"


class UnsupportedSubmission(ValueError):
    """Input is not a deployment submission RoboGuard can review. Rejected, never scored."""


def check_submission(content: Any) -> list[str]:
    """Reasons `content` is outside RoboGuard's scope; empty if it can be reviewed.

    Only shape is checked: missing or malformed fields inside a deployment submission are
    evidence for the rules, not grounds for rejection.
    """
    if not isinstance(content, dict):
        return ["a submission must be a JSON object"]
    if len(json.dumps(content)) > MAX_SUBMISSION_BYTES:
        return [f"submission exceeds {MAX_SUBMISSION_BYTES} bytes"]
    if not any(k in content for k in SUBMISSION_SECTIONS):
        return [f"no deployment submission sections found (expected some of {SUBMISSION_SECTIONS})"]
    if not isinstance(content.get("deployment_plan"), dict):
        return ["a deployment submission needs a deployment_plan object"]
    return []


class ReviewService:
    def __init__(self, deps: ReviewDeps, repo: ReviewRepository, model_name: str) -> None:
        self.deps = deps
        self.repo = repo
        self.model_name = model_name
        self.actions = ActionService(repo, deps.pack)
        for row in repo.submissions():  # make earlier uploads reviewable again
            key = (row["id"], row["revision"])
            if key not in deps.store.case_keys():
                deps.store.add_case(case_from_row(row))

    # ======================================================================== submissions

    def submit(self, payload: Any) -> CaseKey:
        """Accept an uploaded submission: either a bare submission object or a corpus row
        {"id", "revision", "content"}. Identical content maps to the same case."""
        content = (
            payload.get("content")
            if isinstance(payload, dict) and "content" in payload
            else payload
        )
        if problems := check_submission(content):
            raise UnsupportedSubmission("; ".join(problems))
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
        sha = hashlib.sha256(canonical.encode()).hexdigest()
        key = (UPLOAD_PREFIX + sha[:12], 1)
        if key in self.deps.store.case_keys():
            return key
        row = {"id": key[0], "revision": key[1], "content": content}
        case = case_from_row(row)
        self.deps.store.add_case(case)
        self.repo.save_submission(row, case.snapshot_id)
        return key

    def cases(self) -> list[CaseKey]:
        return sorted(self.deps.store.case_keys())

    def case_content(self, key: CaseKey) -> dict[str, Any]:
        return self.deps.store.content(key)

    # ======================================================================== reviews

    async def review(
        self,
        key: CaseKey,
        reference_date: date | None = None,
        on_event: Callable[[TrajectoryEvent], None] | None = None,
    ) -> str:
        """Run and persist one review; returns its ID (also for a FAILED review)."""
        ref = reference_date or (
            date.fromisoformat(config.REFERENCE_DATE) if config.REFERENCE_DATE else date.today()
        )
        context = pin_case(self.deps.store, key, self.deps.pack, ref)
        review_id = uuid.uuid4().hex
        self.repo.start_review(review_id, context, self.model_name)
        try:
            state = await review_case(self.deps, context, on_event)
            self.repo.complete_review(review_id, state)
            self.actions.record(review_id, state)
        except Exception as e:  # infrastructure or integrity failure: keep the record
            self.repo.fail_review(review_id, f"{type(e).__name__}: {e}")
        return review_id

    def history(self, limit: int = 100, case_id: str | None = None) -> list[ReviewSummary]:
        return self.repo.list_reviews(limit, case_id)

    def detail(self, review_id: str) -> ReviewDetail | None:
        return self.repo.get_review(review_id)
