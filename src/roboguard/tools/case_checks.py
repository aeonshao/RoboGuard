"""Mechanical checks computed from a stored submission.

Architecture placement: deterministic tools `spec_check`, `coverage_check` and
`check_revision`. They read raw submission content (never values supplied by a model),
report facts with JSON pointers, and decide nothing: exclusion validity, applicability
and rule outcomes remain with specialists and the Policy Engine.

Values that are missing or non-numeric yield NOT_COMPARABLE / UNDETERMINED; nothing is
inferred, rounded or defaulted.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from roboguard.evidence.pointer import pointer

Content = dict[str, Any]
Comparable = Literal["WITHIN", "OUTSIDE", "NOT_COMPARABLE"]
Coverage = Literal["COVERED", "NOT_COVERED", "NOT_DOCUMENTED", "NOT_COMPARABLE"]
Match = Literal["MATCH", "MISMATCH", "UNDETERMINED"]

_C = "content"  # pointer root: corpus rows nest the submission under /content


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def _range(v: Any) -> tuple[float, float] | None:
    """A scalar is a degenerate range; a two-number list is [low, high]."""
    if (n := _num(v)) is not None:
        return n, n
    if isinstance(v, list) and len(v) == 2 and all(_num(x) is not None for x in v):
        lo, hi = float(v[0]), float(v[1])
        return (lo, hi) if lo <= hi else None
    return None


# ============================================================================ spec_check


class LimitComparison(_Model):
    parameter: str
    subject: str
    relation: Literal["proposed <= limit", "proposed >= limit", "proposed within limit range"]
    proposed: Any
    proposed_pointer: str
    limit: Any
    limit_pointer: str
    result: Comparable
    declared_exclusion_pointer: str | None = None


# (plan or route key, limit key, relation)
_PLAN_LIMITS = (
    ("max_gradient_pct", "max_gradient_pct", "proposed <= limit"),
    ("payload_kg", "max_payload_kg", "proposed <= limit"),
    ("max_speed_ms", "max_speed_ms", "proposed <= limit"),
    ("operating_temp_c", "operating_temp_c", "proposed within limit range"),
)
_ROUTE_LIMITS = (
    ("gradient_pct", "max_gradient_pct", "proposed <= limit"),
    ("floor_gap_mm", "max_floor_gap_mm", "proposed <= limit"),
    ("turning_clearance_mm", "min_turning_clearance_mm", "proposed >= limit"),
)


def _compare(relation: str, proposed: Any, limit: Any) -> Comparable:
    if relation == "proposed within limit range":
        p, lim = _range(proposed), _range(limit)
        if p is None or lim is None:
            return "NOT_COMPARABLE"
        return "WITHIN" if lim[0] <= p[0] and p[1] <= lim[1] else "OUTSIDE"
    p, lim = _num(proposed), _num(limit)
    if p is None or lim is None:
        return "NOT_COMPARABLE"
    ok = p <= lim if relation == "proposed <= limit" else p >= lim
    return "WITHIN" if ok else "OUTSIDE"


def spec_check(content: Content) -> list[LimitComparison]:
    """Compare every declared plan value and route-element value with the robot's
    documented limit of the same kind. Parameters absent from both sides are skipped;
    absent from one side gives NOT_COMPARABLE."""
    plan = content.get("deployment_plan") or {}
    limits = (content.get("robot") or {}).get("documented_limits") or {}
    lim_ptr = (_C, "robot", "documented_limits")
    out: list[LimitComparison] = []

    def add(param, subject, relation, proposed, p_ptr, limit_key, excl=None):
        limit = limits.get(limit_key)
        out.append(
            LimitComparison(
                parameter=param,
                subject=subject,
                relation=relation,
                proposed=proposed,
                proposed_pointer=p_ptr,
                limit=limit,
                limit_pointer=pointer(*lim_ptr, limit_key),
                result=_compare(relation, proposed, limit),
                declared_exclusion_pointer=excl,
            )
        )

    for key, limit_key, relation in _PLAN_LIMITS:
        if key in plan or limit_key in limits:
            ptr = pointer(_C, "deployment_plan", key)
            add(key, "deployment_plan", relation, plan.get(key), ptr, limit_key)

    exclusions = {
        str(e.get("route_element") or e.get("element") or "").strip().lower(): i
        for i, e in enumerate(plan.get("exclusions") or [])
    }
    for i, el in enumerate(plan.get("route_elements") or []):
        name = str(el.get("name") or f"#{i}")
        ex_idx = exclusions.get(name.strip().lower())
        excl = pointer(_C, "deployment_plan", "exclusions", ex_idx) if ex_idx is not None else None
        for key, limit_key, relation in _ROUTE_LIMITS:
            if key in el:
                ptr = pointer(_C, "deployment_plan", "route_elements", i, key)
                add(key, f"route_element:{name}", relation, el[key], ptr, limit_key, excl)
    return out


# ============================================================================ coverage_check


class CoverageItem(_Model):
    artifact_id: str
    parameter: str
    proposed: Any
    proposed_pointer: str
    documented: Any
    documented_pointer: str
    result: Coverage


def _range_covered(proposed: Any, documented: Any) -> Coverage:
    p, d = _range(proposed), _range(documented)
    if p is None:
        return "NOT_COMPARABLE"
    if documented is None:
        return "NOT_DOCUMENTED"
    if d is None:
        return "NOT_COMPARABLE"
    return "COVERED" if d[0] <= p[0] and p[1] <= d[1] else "NOT_COVERED"


def _at_least(proposed: Any, documented: Any) -> Coverage:
    p, d = _num(proposed), _num(documented)
    if p is None:
        return "NOT_COMPARABLE"
    if documented is None:
        return "NOT_DOCUMENTED"
    if d is None:
        return "NOT_COMPARABLE"
    return "COVERED" if d >= p else "NOT_COVERED"


# (plan key, report conditions key, comparison). Lighting and reflectivity are
# checked only when the plan declares them.
_COVERAGE: tuple[tuple[str, str, Callable[[Any, Any], Coverage]], ...] = (
    ("operating_temp_c", "temp_c", _range_covered),
    ("peak_pedestrian_density_per_100m2", "pedestrian_density_per_100m2", _at_least),
    ("lighting_lux", "lighting_lux", _range_covered),
    ("floor_reflectivity_gu", "floor_reflectivity_gu", _range_covered),
)
_ALWAYS_CHECKED = {"operating_temp_c", "peak_pedestrian_density_per_100m2"}


def coverage_check(content: Content, readable: set[str]) -> list[CoverageItem]:
    """Per report and per condition, whether the report's documented test conditions cover
    the plan's declared condition. Only reports in `readable` (artifact IDs whose bodies
    are retrievable) are examined. Each parameter is checked independently: this does
    NOT establish coverage of a combination of conditions."""
    plan = content.get("deployment_plan") or {}
    out: list[CoverageItem] = []
    for idx, report in enumerate(content.get("cited_reports") or []):
        aid = report.get("artifact_id")
        if aid not in readable:
            continue
        cond = report.get("conditions_covered") or {}
        cond_ptr = (_C, "cited_reports", idx, "conditions_covered")
        for plan_key, cond_key, check in _COVERAGE:
            if plan_key not in plan and plan_key not in _ALWAYS_CHECKED:
                continue
            out.append(
                CoverageItem(
                    artifact_id=aid,
                    parameter=plan_key,
                    proposed=plan.get(plan_key),
                    proposed_pointer=pointer(_C, "deployment_plan", plan_key),
                    documented=cond.get(cond_key),
                    documented_pointer=pointer(*cond_ptr, cond_key),
                    result=check(plan.get(plan_key), cond.get(cond_key)),
                )
            )
        documented_surfaces = cond.get("floor_surfaces")
        normalized = (
            {str(s).strip().lower() for s in documented_surfaces}
            if isinstance(documented_surfaces, list)
            else None
        )
        for s_idx, surface in enumerate(plan.get("floor_surfaces") or []):
            result: Coverage = (
                "NOT_DOCUMENTED"
                if normalized is None
                else "COVERED"
                if str(surface).strip().lower() in normalized
                else "NOT_COVERED"
            )
            out.append(
                CoverageItem(
                    artifact_id=aid,
                    parameter=f"floor_surface:{surface}",
                    proposed=surface,
                    proposed_pointer=pointer(_C, "deployment_plan", "floor_surfaces", s_idx),
                    documented=documented_surfaces,
                    documented_pointer=pointer(*cond_ptr, "floor_surfaces"),
                    result=result,
                )
            )
    return out


# ============================================================================ check_revision


class FieldMatch(_Model):
    report_value: Any
    report_pointer: str
    declared_value: Any
    declared_pointer: str
    result: Match


class RelatedRevision(_Model):
    artifact_id: str
    revision: Any
    issue_date: Any
    supersedes_revision: Any


class RevisionCheck(_Model):
    artifact_id: str
    report_id: Any
    revision: Any
    evidence_role: Any
    hardware: FieldMatch
    software: FieldMatch
    other_revisions: tuple[RelatedRevision, ...]
    superseded_by: tuple[str, ...]


def _match(report_value: Any, declared: Any) -> Match:
    if not isinstance(report_value, str) or not isinstance(declared, str):
        return "UNDETERMINED"
    if not report_value.strip() or not declared.strip():
        return "UNDETERMINED"
    return "MATCH" if report_value.strip() == declared.strip() else "MISMATCH"


def check_revision(content: Content, artifact_id: str) -> RevisionCheck | None:
    """Configuration match (exact string equality) between one submitted report and the
    declared robot configuration, plus other submitted revisions of the same report ID.
    Returns None if the artifact is not a submitted report."""
    reports = content.get("cited_reports") or []
    idx = next((i for i, r in enumerate(reports) if r.get("artifact_id") == artifact_id), None)
    if idx is None:
        return None
    rep, robot = reports[idx], content.get("robot") or {}
    rp = (_C, "cited_reports", idx)
    siblings = [
        r
        for r in reports
        if r.get("report_id") == rep.get("report_id") and r.get("artifact_id") != artifact_id
    ]
    return RevisionCheck(
        artifact_id=artifact_id,
        report_id=rep.get("report_id"),
        revision=rep.get("revision"),
        evidence_role=rep.get("evidence_role"),
        hardware=FieldMatch(
            report_value=rep.get("hw_revision"),
            report_pointer=pointer(*rp, "hw_revision"),
            declared_value=robot.get("hardware_revision"),
            declared_pointer=pointer(_C, "robot", "hardware_revision"),
            result=_match(rep.get("hw_revision"), robot.get("hardware_revision")),
        ),
        software=FieldMatch(
            report_value=rep.get("sw_version"),
            report_pointer=pointer(*rp, "sw_version"),
            declared_value=robot.get("software_version"),
            declared_pointer=pointer(_C, "robot", "software_version"),
            result=_match(rep.get("sw_version"), robot.get("software_version")),
        ),
        other_revisions=tuple(
            RelatedRevision(
                artifact_id=r.get("artifact_id"),
                revision=r.get("revision"),
                issue_date=r.get("issue_date"),
                supersedes_revision=r.get("supersedes_revision"),
            )
            for r in siblings
        ),
        superseded_by=tuple(
            r["artifact_id"]
            for r in siblings
            if rep.get("revision") is not None
            and r.get("supersedes_revision") == rep.get("revision")
        ),
    )
