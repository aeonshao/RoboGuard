"""Action Service: the only component allowed to write decisions.

Architecture placement: "Action Service (deterministic)". Before recording, it recomputes
the decision with the Policy Engine from the run's obligations and current findings and
refuses to record a proposal whose digest differs, so no model output and no tampering
between finalization and recording can change a decision. Recording also opens a human
review task when the decision requires one, and saves the decision as a precedent so
later similar cases can retrieve it.

Alpha scope (FP3 "safe execution"): proposed actions are recorded but never executed; the
audit ledger says so explicitly. Reviewer approval bound to the decision digest, and
execution of approved actions, are FP4.
"""

from __future__ import annotations

from roboguard.contracts import DecisionProposal
from roboguard.policy import PolicyPack
from roboguard.policy_engine import decide
from roboguard.precedents import system_record
from roboguard.storage.repository import ReviewRepository
from roboguard.workflow.state import ReviewState, current_findings

ACTOR = "action_service"


class DecisionMismatch(RuntimeError):
    """The proposal does not match a recomputation from its own findings."""


class ActionService:
    def __init__(self, repo: ReviewRepository, pack: PolicyPack) -> None:
        self.repo = repo
        self.pack = pack

    def record(self, review_id: str, state: ReviewState) -> DecisionProposal:
        proposed = state["decision"]
        recomputed = decide(
            self.pack,
            state["context"],
            state["obligations"],
            current_findings(state),
            halted_reason=state.get("halted_reason"),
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
            (
                "ACTION_PROPOSED",
                {
                    "action": proposed.primary_action,
                    "executed": False,
                    "requires_human_review": proposed.requires_human_review,
                },
            ),
        ]
        if proposed.requires_human_review:
            events.append(("REVIEW_TASK_OPENED", {"reasons": list(proposed.review_reasons)}))
        precedent = system_record(
            review_id,
            proposed,
            state.get("case_description", ""),
            state.get("case_embedding"),
            state.get("embedding_model", ""),
        )
        self.repo.record_decision(
            review_id, proposed, digest, actor=ACTOR, events=events, precedent=precedent
        )
        return proposed
