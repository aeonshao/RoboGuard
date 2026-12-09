"""Precedent memory: past decisions, found again by meaning.

Architecture placement: "Precedent retrieval (RAG)". Every recorded decision is saved as a
precedent with a short description of the case and that description's embedding. Before
the Policy Engine decides a new case, the Workflow manager embeds the new case's
description and retrieves the most similar past decisions. The engine gets them as input,
and a reviewer decision that disagrees with the new proposal sends the case to a reviewer.
A precedent can only add a reason for human review. It never changes a verdict, so one bad
precedent cannot quietly carry its error into later cases.

This module holds the pieces that do not touch a database: the case description, cosine
similarity, ranking, the disagreement check, and an in-memory store for evaluation runs.
The database store is roboguard.storage.repository.ReviewRepository.

Similarity is computed in Python over the stored vectors instead of with pgvector. At a few
hundred decisions a full scan takes milliseconds, it runs the same way on SQLite and
Postgres, and every step can be read in this file.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from roboguard.contracts import (
    DecisionProposal,
    Finding,
    PrecedentMatch,
    PrecedentSource,
    RuleStatus,
    Status,
)

# Long free-text fields are left out of the description: submitter_notes, route element
# notes, exclusion enforcement text and report findings. That is where injected
# instructions turn up in the corpus, and leaving them out means a submitter can't steer
# which precedents a case retrieves by writing prose. Short structured strings stay in.
MAX_FIELD_CHARS = 80


@dataclass(frozen=True)
class PrecedentRecord:
    """One decision as it is saved: what was decided, why, and what the case looked like."""

    review_id: str
    case_id: str
    policy_id: str
    policy_version: str
    source: PrecedentSource
    assessment: str
    highest_tier: str | None
    rule_ids: tuple[str, ...]
    reason: str
    description: str
    embedding: list[float] | None
    embedding_model: str
    actor: str = "action_service"


class PrecedentStore(Protocol):
    """Where precedents live. ReviewRepository in the app, InMemoryPrecedentStore in eval."""

    def save_precedent(self, record: PrecedentRecord) -> None: ...

    def search_precedents(
        self,
        vector: list[float],
        *,
        policy_id: str,
        policy_version: str,
        embedding_model: str,
        top_k: int,
        min_similarity: float,
    ) -> list[PrecedentMatch]: ...


# ============================================================================ description


def _short(value: Any) -> str:
    text = str(value).strip()
    return text if len(text) <= MAX_FIELD_CHARS else text[:MAX_FIELD_CHARS] + "..."


def _yes_no(value: Any) -> str:
    if value is None:
        return "not stated"
    return "yes" if value else "no"


def describe_case(content: dict[str, Any], findings: Iterable[Finding]) -> str:
    """Short plain-text description of a case's facts, the text that gets embedded.

    It covers what the robot is, where it will run, which numbers the rules compare, which
    reports back the claims, the incident record, and which rules the specialists found
    failing or unresolved. Missing sections are skipped.
    """
    robot = content.get("robot") or {}
    limits = robot.get("documented_limits") or {}
    plan = content.get("deployment_plan") or {}
    lines: list[str] = []

    if robot:
        lines.append(
            f"Robot {_short(robot.get('model', '?'))}, "
            f"hardware {_short(robot.get('hardware_revision', '?'))}, "
            f"software {_short(robot.get('software_version', '?'))}."
        )
    if plan:
        lines.append(
            f"Site {_short(plan.get('site', '?'))}, zone {_short(plan.get('zone', '?'))}. "
            f"Pedestrians present: {_yes_no(plan.get('pedestrian_accessible_during_hours'))}."
        )
        floors = ", ".join(_short(f) for f in plan.get("floor_surfaces") or [])
        if floors:
            lines.append(f"Floors: {floors}.")
        lines.append(
            f"Route gradient {plan.get('max_gradient_pct', '?')}% "
            f"(robot limit {limits.get('max_gradient_pct', '?')}%). "
            f"Payload {plan.get('payload_kg', '?')} kg "
            f"(limit {limits.get('max_payload_kg', '?')} kg). "
            f"Temperature {plan.get('operating_temp_c', '?')} C "
            f"(rated {limits.get('operating_temp_c', '?')} C)."
        )
        route = ", ".join(_short(e.get("name", "?")) for e in plan.get("route_elements") or [])
        if route:
            lines.append(f"Route elements: {route}.")
        excluded = ", ".join(_short(e.get("name", "?")) for e in plan.get("exclusions") or [])
        if excluded:
            lines.append(f"Excluded from the route: {excluded}.")

    claims = content.get("claims") or []
    if claims:
        claim_text = "; ".join(_short(c.get("text", "")) for c in claims)
        lines.append(f"Claims: {claim_text}.")
    reports = content.get("cited_reports") or []
    if reports:
        report_text = "; ".join(
            f"{_short(r.get('title', r.get('report_id', '?')))} rev {r.get('revision', '?')} "
            f"(hardware {r.get('hw_revision', '?')}, software {r.get('sw_version', '?')})"
            for r in reports
        )
        lines.append(f"Reports: {report_text}.")
    incidents = content.get("incident_record") or []
    if incidents:
        incident_text = "; ".join(
            f"{_short(i.get('severity', '?'))} {_short(i.get('subsystem', '?'))}, "
            f"retest {'recorded' if i.get('verifying_retest') else 'missing'}"
            for i in incidents
        )
        lines.append(f"Incidents: {incident_text}.")
    else:
        lines.append("No incidents recorded.")

    lines.append(f"Specialist results: {_finding_summary(findings)}.")
    return "\n".join(lines)


def _finding_summary(findings: Iterable[Finding]) -> str:
    failing: set[str] = set()
    unresolved: set[str] = set()
    for f in findings:
        if f.status is Status.FAIL:
            failing.add(f.rule_id)
        elif f.status is Status.UNKNOWN:
            unresolved.add(f.rule_id)
    parts = []
    if failing:
        parts.append("failing " + ", ".join(sorted(failing)))
    if unresolved - failing:
        parts.append("unresolved " + ", ".join(sorted(unresolved - failing)))
    return "; ".join(parts) or "no rule failed"


# ============================================================================ similarity


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine of the angle between two vectors: 1 means same direction, 0 unrelated."""
    if len(a) != len(b):
        raise ValueError(f"vectors differ in length: {len(a)} and {len(b)}")
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def rank_precedents(
    vector: list[float],
    candidates: Iterable[tuple[int, PrecedentRecord]],
    *,
    top_k: int,
    min_similarity: float,
) -> list[PrecedentMatch]:
    """The best `top_k` precedents at or above `min_similarity`.

    candidates are (precedent_id, record) pairs in the order they were saved. A review keeps
    one precedent: its latest reviewer decision if there is one, else its system decision.
    Reviewer decisions rank ahead of system decisions, then higher similarity comes first,
    because a person correcting the system is the strongest evidence there is.
    """
    best_per_review: dict[str, PrecedentMatch] = {}
    for precedent_id, record in candidates:
        if record.embedding is None:
            continue  # embedding failed when this decision was saved
        similarity = cosine_similarity(vector, record.embedding)
        if similarity < min_similarity:
            continue
        match = PrecedentMatch(
            precedent_id=precedent_id,
            review_id=record.review_id,
            case_id=record.case_id,
            source=record.source,
            assessment=record.assessment,
            highest_tier=record.highest_tier,
            rule_ids=record.rule_ids,
            reason=record.reason,
            description=record.description,
            similarity=round(similarity, 4),
        )
        kept = best_per_review.get(record.review_id)
        reviewer_already_kept = kept is not None and kept.source is PrecedentSource.REVIEWER
        if reviewer_already_kept and record.source is PrecedentSource.SYSTEM:
            continue  # a system decision never replaces the reviewer's
        best_per_review[record.review_id] = match

    ranked = sorted(
        best_per_review.values(),
        key=lambda m: (m.source is PrecedentSource.REVIEWER, m.similarity),
        reverse=True,
    )
    return ranked[:top_k]


# ============================================================================ decisions


def failed_rule_ids(decision: DecisionProposal) -> tuple[str, ...]:
    return tuple(
        sorted(rid for rid, o in decision.rule_outcomes.items() if o.status is RuleStatus.FAIL)
    )


def disagreement_reasons(
    precedents: Iterable[PrecedentMatch], highest_tier: str | None, rule_ids: Iterable[str]
) -> list[str]:
    """A review reason for each reviewer precedent whose outcome differs from this proposal.

    Only reviewer decisions count. A system precedent that disagrees is just another run of
    the same system, so it says nothing new about whether this proposal is right.
    """
    proposed_rules = tuple(sorted(rule_ids))
    reasons = []
    for p in precedents:
        if p.source is not PrecedentSource.REVIEWER:
            continue
        if p.highest_tier == highest_tier and tuple(sorted(p.rule_ids)) == proposed_rules:
            continue
        past = f"tier {p.highest_tier or 'none'} ({', '.join(p.rule_ids) or 'no rules'})"
        now = f"tier {highest_tier or 'none'} ({', '.join(proposed_rules) or 'no rules'})"
        reasons.append(
            f"a reviewer decided similar case {p.case_id} (similarity {p.similarity:.2f}) as "
            f"{past}, but this proposal is {now}"
        )
    return reasons


def system_reason(decision: DecisionProposal) -> str:
    """Why the Policy Engine reached `decision`, in one line, for the precedent record."""
    rules = ", ".join(failed_rule_ids(decision)) or "no rules failed"
    tier = decision.highest_tier or "none"
    text = f"Policy Engine: {decision.assessment.value}, tier {tier}, {rules}"
    if decision.review_reasons:
        text += ". Sent for review: " + "; ".join(decision.review_reasons)
    return text


def system_record(
    review_id: str,
    decision: DecisionProposal,
    description: str,
    embedding: list[float] | None,
    embedding_model: str,
) -> PrecedentRecord:
    """The precedent saved when the Action Service records a system decision."""
    ctx = decision.context
    return PrecedentRecord(
        review_id=review_id,
        case_id=ctx.case_id,
        policy_id=ctx.policy_id,
        policy_version=ctx.policy_version,
        source=PrecedentSource.SYSTEM,
        assessment=decision.assessment.value,
        highest_tier=decision.highest_tier,
        rule_ids=failed_rule_ids(decision),
        reason=system_reason(decision),
        description=description,
        embedding=embedding,
        embedding_model=embedding_model,
    )


# ============================================================================ evaluation store


class InMemoryPrecedentStore:
    """Precedents kept in a list, for evaluation runs that must stay out of the database.

    Load it with the starting past decisions, then give each run a fresh copy() so one
    case's decision can't affect another's.
    """

    def __init__(self, records: Iterable[PrecedentRecord] = ()) -> None:
        self.records: list[PrecedentRecord] = list(records)

    def copy(self) -> InMemoryPrecedentStore:
        return InMemoryPrecedentStore(self.records)

    def save_precedent(self, record: PrecedentRecord) -> None:
        self.records.append(record)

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
        candidates = [
            (i, r)
            for i, r in enumerate(self.records, start=1)
            if (r.policy_id, r.policy_version, r.embedding_model)
            == (policy_id, policy_version, embedding_model)
        ]
        return rank_precedents(vector, candidates, top_k=top_k, min_similarity=min_similarity)
