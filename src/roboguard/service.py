"""Application layer: the Action Service, the review service and the process runtime.

Action Service: the only writer of decisions. It recomputes each decision from its own
findings and refuses mismatches, saves the decision as a precedent for later similar cases,
and carries out the Action agent's RecordAction call: the action applies at once when the
decision needs no human review, and otherwise waits for a reviewer's approval. Actions take
effect only inside RoboGuard's own records.
Review service: accepts uploads (rejecting non-submissions as unsupported), runs and
persists reviews, serves history. Runtime: builds everything once per process.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from tavily import TavilyClient

from roboguard import config
from roboguard.action_agent import (
    AGENT,
    APPROVAL_SENTENCE,
    RecordAction,
    fallback_notice,
    propose_action,
)
from roboguard.contracts import Assessment, DecisionProposal, Finding, RuleStatus
from roboguard.database import (
    AWAITING_APPROVAL,
    COMPLETED,
    SYSTEM_ACTOR,
    ReviewDetail,
    ReviewRepository,
    ReviewSummary,
    init_db,
    make_engine,
)
from roboguard.evidence import CaseKey, EvidenceStore, case_from_row
from roboguard.llm import chat_model, embedding_model
from roboguard.manager import ReviewDeps, pin_case, review_case
from roboguard.mcp_auth import TokenIssuer
from roboguard.mcp_server import serve_in_thread
from roboguard.policy import PolicyPack, load_policy
from roboguard.policy_engine import decide
from roboguard.precedents import system_record
from roboguard.specialists import check_coverage
from roboguard.state import RerunSeed, ReviewState, TrajectoryEvent, current_findings
from roboguard.websearch import LiveSearch

# ================================================================================= Action Service

ACTOR = SYSTEM_ACTOR


class DecisionMismatch(RuntimeError):
    """The proposal does not match a recomputation from its own findings."""


class ReviewActionError(ValueError):
    """A reviewer action is not allowed in the review's current state."""


class ActionService:
    def __init__(self, repo: ReviewRepository, pack: PolicyPack) -> None:
        self.repo = repo
        self.pack = pack

    def record(
        self,
        review_id: str,
        state: ReviewState,
        call: RecordAction | None = None,
        agent_error: str | None = None,
    ) -> DecisionProposal:
        """Verify and record a decision, carrying out the Action agent's RecordAction call.

        call: the agent's write-tool call; agent_error: why there is none. A missing call, or
        one naming any action but the decided one, falls back to a fixed notice, since the
        action itself comes from the Policy Engine and stays the same.
        """
        proposed = state["decision"]
        recomputed = decide(
            self.pack,
            state["context"],
            state["obligations"],
            current_findings(state),
            halted_reason=state.get("halted_reason"),
            unsupported_reason=state.get("unsupported_reason"),
            precedents=state.get("precedents", []),
            decision_id=proposed.decision_id,
            now=proposed.created_at,
        )
        digest = proposed.digest()
        if recomputed.digest() != digest:
            self.repo.append_event(
                review_id,
                "DECISION_REJECTED",
                ACTOR,
                {"proposed_digest": digest, "recomputed_digest": recomputed.digest()},
            )
            raise DecisionMismatch("decision does not match recomputation from its findings")
        events = [
            (
                "DECISION_RECORDED",
                {
                    "digest": digest,
                    "assessment": proposed.assessment.value,
                    "highest_tier": proposed.highest_tier,
                    "primary_action": proposed.primary_action,
                },
            ),
            ("ACTION_PROPOSED", self._proposal(proposed, call, agent_error)),
        ]
        if proposed.requires_human_review:
            # T3/T4, unresolved and incomplete decisions: the status change waits for approval
            events.append(("REVIEW_TASK_OPENED", {"reasons": list(proposed.review_reasons)}))
            events.append(("ACTION_AWAITING_APPROVAL", {"action": proposed.primary_action}))
        else:
            events.append(("ACTION_APPLIED", {"action": proposed.primary_action}))
        precedent = system_record(
            review_id,
            proposed,
            state.get("case_description", ""),
            state.get("case_embedding"),
        )
        self.repo.record_decision(
            review_id, proposed, digest, actor=ACTOR, events=events, precedent=precedent
        )
        return proposed

    def _proposal(
        self, decision: DecisionProposal, call: RecordAction | None, agent_error: str | None
    ) -> dict:
        """The ACTION_PROPOSED event: the action and the notice, and who wrote the notice."""
        if call is not None and call.action_id != decision.primary_action:
            agent_error = f"refused action {call.action_id!r}"
            call = None
        if call is not None:
            notice = call.notice.strip()
            if decision.requires_human_review and APPROVAL_SENTENCE not in notice:
                notice = f"{notice} {APPROVAL_SENTENCE}"  # the wait is stated, whatever it wrote
            return {"action": call.action_id, "notice": notice, "by": AGENT}
        return {
            "action": decision.primary_action,
            "notice": fallback_notice(self.pack, decision),
            "by": f"{ACTOR} (fallback)",
            "agent_error": agent_error or "no call from the action agent",
        }

    def approve(self, review_id: str, digest: str, *, reviewer: str, note: str = "") -> None:
        """Apply a decision's status change after a reviewer approves exactly this decision.

        The reviewer must have seen the current digest, and the stored decision must still
        hash to it. The approval is also saved as a reviewer precedent.
        """
        detail = self._verified(review_id, digest)
        if detail.summary.workflow != AWAITING_APPROVAL:
            raise ReviewActionError("this decision is not awaiting approval")
        events = [("ACTION_APPROVED", {"digest": digest, "note": note})]
        events.append(("ACTION_APPLIED", {"action": detail.summary.primary_action}))
        if not self.repo.approve(review_id, digest, reviewer=reviewer, events=events):
            raise ReviewActionError("the decision was already resolved or has changed")
        decision = detail.decision or {}
        self.repo.record_reviewer_decision(
            review_id,
            assessment=decision.get("assessment", ""),
            highest_tier=decision.get("highest_tier"),
            rule_ids=failed_rules(decision),
            reason=note or "Approved the proposed decision.",
            reviewer=reviewer,
        )

    def reject(
        self,
        review_id: str,
        digest: str,
        *,
        reviewer: str,
        note: str,
        failing_rules: list[str],
        reopen_rules: list[str],
    ) -> int:
        """Record a reviewer's rejection as an override and return its ID.

        failing_rules: the rules the reviewer considers violated (empty = compliant); the
            corrected tier is derived from them, so it cannot disagree with them.
        reopen_rules: the rules the re-run must re-investigate.
        The override is also saved as a reviewer precedent for future similar cases.
        """
        if not note.strip():
            raise ReviewActionError("a rejection needs a note explaining what is wrong")
        unknown = sorted((set(failing_rules) | set(reopen_rules)) - set(self.pack.rules))
        if unknown:
            raise ReviewActionError(f"unknown rules: {', '.join(unknown)}")
        if not reopen_rules:
            raise ReviewActionError("choose at least one rule to re-investigate")
        self._verified(review_id, digest)
        tiers = [self.pack.tier(self.pack.rules[r].tier_id) for r in failing_rules]
        tier = max(tiers, key=lambda t: t.rank).tier_id if tiers else None
        assessment = (Assessment.VIOLATIONS_FOUND if tiers else Assessment.COMPLIANT).value
        override_id = self.repo.record_override(
            review_id,
            digest,
            reviewer=reviewer,
            note=note,
            corrected_assessment=assessment,
            corrected_tier=tier,
            corrected_rule_ids=sorted(failing_rules),
            reopened_rule_ids=sorted(reopen_rules),
            events=[("OVERRIDE_RECORDED", {"note": note, "reopened": sorted(reopen_rules)})],
        )
        if override_id is None:
            raise ReviewActionError("the decision was already overridden or has changed")
        self.repo.record_reviewer_decision(
            review_id,
            assessment=assessment,
            highest_tier=tier,
            rule_ids=sorted(failing_rules),
            reason=note,
            reviewer=reviewer,
        )
        return override_id

    def _verified(self, review_id: str, digest: str) -> ReviewDetail:
        """The review, after checking the stored decision is intact and is the one the
        reviewer saw."""
        detail = self.repo.get_review(review_id)
        if detail is None or detail.summary.status != COMPLETED or detail.decision is None:
            raise ReviewActionError("only a completed review with a decision can be resolved")
        stored = DecisionProposal.model_validate(detail.decision).digest()
        if stored != detail.decision_digest:
            raise DecisionMismatch("the stored decision does not match its recorded digest")
        if digest != stored:
            raise ReviewActionError("the decision changed since it was shown; reload it")
        return detail


def failed_rules(decision: dict) -> list[str]:
    """Rule IDs a stored decision found violated."""
    outcomes = decision.get("rule_outcomes", {})
    return sorted(r for r, o in outcomes.items() if o["status"] == RuleStatus.FAIL.value)


# ================================================================================= review service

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
        for record in repo.snapshots():  # live retrievals cited by earlier reviews
            deps.store.add_live(record)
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
        seed: RerunSeed | None = None,
    ) -> str:
        """Run and persist one review; returns its ID (also for a FAILED review)."""
        ref = reference_date or (
            date.fromisoformat(config.REFERENCE_DATE) if config.REFERENCE_DATE else date.today()
        )
        context = pin_case(self.deps.store, key, self.deps.pack, ref)
        review_id = uuid.uuid4().hex
        self.repo.start_review(review_id, context, self.model_name)
        try:
            state = await review_case(self.deps, context, on_event, seed)
            self.repo.complete_review(review_id, state)
            call, agent_error = await propose_action(
                self.deps.model, self.deps.pack, state["decision"]
            )
            self.actions.record(review_id, state, call, agent_error)
        except Exception as e:  # infrastructure or integrity failure: keep the record
            self.repo.fail_review(review_id, f"{type(e).__name__}: {e}")
        return review_id

    def approve(self, review_id: str, digest: str, *, reviewer: str, note: str = "") -> None:
        self.actions.approve(review_id, digest, reviewer=reviewer, note=note)

    async def reject_and_rerun(
        self,
        review_id: str,
        digest: str,
        *,
        reviewer: str,
        note: str,
        failing_rules: list[str],
        reopen_rules: list[str],
        on_event: Callable[[TrajectoryEvent], None] | None = None,
    ) -> str:
        """Record the rejection as an override, return the case to the Supervisor with the
        reviewer's note, re-run only the reopened rules, and return the new review's ID."""
        override_id = self.actions.reject(
            review_id,
            digest,
            reviewer=reviewer,
            note=note,
            failing_rules=failing_rules,
            reopen_rules=reopen_rules,
        )
        previous = self.repo.get_review(review_id)
        decision = previous.decision or {}
        context = decision.get("context", {})
        key = (previous.summary.case_id, previous.summary.revision)
        seed = None
        if (
            context.get("policy_sha256") == self.deps.pack.sha256
            and key in self.deps.store.case_keys()
        ):
            seed = RerunSeed(
                previous_review_id=review_id,
                reviewer_note=note,
                reopen_rules=tuple(sorted(reopen_rules)),
                findings=tuple(Finding.model_validate(f) for f in previous.findings),
                pending=tuple(
                    (rule_id, subject)
                    for rule_id, o in decision.get("rule_outcomes", {}).items()
                    for subject in o["pending_subjects"]
                ),
            )
        # a changed policy or an unknown case cannot reuse findings: run the case in full
        rerun_id = await self.review(
            key, date.fromisoformat(previous.reference_date), on_event, seed
        )
        self.repo.link_rerun(override_id, rerun_id)
        return rerun_id

    def history(self, limit: int = 100, case_id: str | None = None) -> list[ReviewSummary]:
        return self.repo.list_reviews(limit, case_id)

    def latest_reviews(self) -> list[ReviewSummary]:
        """The most recent review of every case revision (for the case queue)."""
        return self.repo.latest_reviews()

    def detail(self, review_id: str) -> ReviewDetail | None:
        return self.repo.get_review(review_id)


# ======================================================================================== runtime


@dataclass
class Runtime:
    service: ReviewService
    pack: PolicyPack
    store: EvidenceStore
    model_name: str
    # One review at a time per process: protects the provider rate limit and daily quota.
    review_lock: threading.Lock = field(default_factory=threading.Lock)
    _stack: contextlib.ExitStack = field(default_factory=contextlib.ExitStack, repr=False)

    def close(self) -> None:
        self._stack.close()


class ConfigurationError(RuntimeError):
    """A required deployment setting is missing."""


def build_runtime(
    model: BaseChatModel | None = None,
    model_name: str = config.LLM_MODEL,
    database_url: str = config.DATABASE_URL,
    embedder: Embeddings | None = None,
) -> Runtime:
    if config.ENV == "deploy" and database_url.startswith("sqlite"):
        # A local file is erased whenever a hosted container restarts: refuse to lose history.
        raise ConfigurationError("ROBOGUARD_DATABASE_URL must be set when ROBOGUARD_ENV=deploy")
    pack = load_policy(
        config.POLICY_ID, config.POLICY_VERSION, allow_draft=config.ALLOW_DRAFT_POLICY
    )
    check_coverage(pack)  # fail at startup, not mid-review
    store = EvidenceStore()
    engine = make_engine(database_url)
    init_db(engine)
    repo = ReviewRepository(engine)

    stack = contextlib.ExitStack()
    secret = secrets.token_urlsafe(48)  # never leaves this process
    live = None
    if config.EXTERNAL_SEARCH == "auto" and config.TAVILY_API_KEY:

        def keep(record: dict) -> None:
            store.add_live(record)
            repo.save_snapshot(record)

        live = LiveSearch(TavilyClient(config.TAVILY_API_KEY), on_snapshot=keep)
    mcp_url = stack.enter_context(serve_in_thread(store, secret, live))
    deps = ReviewDeps(
        pack=pack,
        store=store,
        model=model or chat_model(),
        issuer=TokenIssuer(secret),
        mcp_url=mcp_url,
        precedents=repo,  # past decisions live in the same database as reviews
        embedder=embedder or embedding_model(),
    )
    service = ReviewService(deps, repo, model_name)
    return Runtime(service=service, pack=pack, store=store, model_name=model_name, _stack=stack)
