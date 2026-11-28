"""Deterministic subject catalog: every addressable thing in a submission, with a stable ID.

Architecture placement: evidence gateway output used by the Workflow manager (to register
obligations), specialists (to address findings) and the Finding validator (to reject
unknown subjects). IDs come from submission structure, never from a model, so all
components agree on them and a model cannot invent or omit a subject silently.

Which subjects a rule applies to is a semantic question answered by the Intake
specialist; this module only enumerates. Catalog entries carry pointers, not text, so
no untrusted content enters prompts through this path.

ID scheme (stable within one submission revision):
    configuration               the proposed robot configuration
    submission                  the submission as a whole (screening-type rules)
    plan:<key>                  one declared deployment-plan field
    claim:<i>                   i-th claim
    report:<artifact_id>        a submitted report
    route_element:<i>           i-th route element
    exclusion:<i>               i-th declared exclusion
    incident:<i>                i-th incident-record entry
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from roboguard.evidence.pointer import pointer

_C = "content"
_PLAN_COLLECTIONS = {"route_elements", "exclusions"}  # enumerated individually below


class Subject(BaseModel):
    model_config = ConfigDict(frozen=True)

    subject_id: str
    kind: str
    pointer: str


def enumerate_subjects(content: dict[str, Any]) -> list[Subject]:
    subjects = [
        Subject(subject_id="submission", kind="submission", pointer=pointer(_C)),
        Subject(subject_id="configuration", kind="configuration", pointer=pointer(_C, "robot")),
    ]
    plan = content.get("deployment_plan") or {}
    subjects += [
        Subject(subject_id=f"plan:{k}", kind="plan", pointer=pointer(_C, "deployment_plan", k))
        for k in plan
        if k not in _PLAN_COLLECTIONS
    ]
    for kind, path in (
        ("claim", ("claims",)),
        ("route_element", ("deployment_plan", "route_elements")),
        ("exclusion", ("deployment_plan", "exclusions")),
        ("incident", ("incident_record",)),
    ):
        node: Any = content
        for part in path:
            node = (node or {}).get(part)
        subjects += [
            Subject(subject_id=f"{kind}:{i}", kind=kind, pointer=pointer(_C, *path, i))
            for i in range(len(node or []))
        ]
    for i, r in enumerate(content.get("cited_reports") or []):
        aid = r.get("artifact_id") or f"#{i}"
        subjects.append(
            Subject(
                subject_id=f"report:{aid}",
                kind="report",
                pointer=pointer(_C, "cited_reports", i),
            )
        )
    return subjects
