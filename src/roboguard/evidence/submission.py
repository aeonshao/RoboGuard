"""Typed, tolerant view of a deployment submission.

Architecture placement: "Submission API and evidence gateway". This is the shape the
gateway hands to deterministic tools (spec_check, compare_quantity, ...) and from
which specialists receive scoped evidence. It is a *view*, not a validator:

    * Every field is optional and loosely typed. A missing revision, a placeholder
      version string or a non-numeric quantity is evidence that a rule must judge,
      not a parsing error the gateway should reject.
    * Unknown fields are kept (extra="allow") so a new dataset release loads without
      code changes; tools simply ignore what they do not use.
    * Nothing here normalizes units or interprets values. That belongs to the
      deterministic tools so the interpretation is recorded with its inputs.

All text fields are untrusted submitter content and must never be treated as
instructions by any component.
"""

from __future__ import annotations

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

Number = int | float
Loose = Number | str | None  # value as submitted; tools decide whether it is usable


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)


class Operator(_Open):
    name: str | None = None
    operator_id: str | None = None


class DocumentedLimits(_Open):
    """Manufacturer limits for the robot configuration (inputs to spec_check)."""

    max_gradient_pct: Loose = None
    max_floor_gap_mm: Loose = None
    max_payload_kg: Loose = None
    max_speed_ms: Loose = None
    min_turning_clearance_mm: Loose = None
    operating_temp_c: list[Loose] | None = None


class Robot(_Open):
    """The proposed configuration: model, hardware revision, software version."""

    model: str | None = None
    hardware_revision: str | None = None
    software_version: str | None = None
    documented_limits: DocumentedLimits = Field(default_factory=DocumentedLimits)


class RouteElement(_Open):
    name: str | None = None
    gradient_pct: Loose = None
    floor_gap_mm: Loose = None
    turning_clearance_mm: Loose = None
    notes: str | None = None


class Exclusion(_Open):
    """A route element the plan declares out of scope, and how access is restricted."""

    route_element: str | None = Field(
        default=None, validation_alias=AliasChoices("route_element", "element")
    )
    enforcement: str | None = None
    reason: str | None = None


class DeploymentPlan(_Open):
    site: str | None = None
    zone: str | None = None
    hours_of_operation: str | None = None
    pedestrian_accessible_during_hours: bool | str | None = None
    floor_surfaces: list[str] = Field(default_factory=list)
    max_gradient_pct: Loose = None
    peak_pedestrian_density_per_100m2: Loose = None
    route_elements: list[RouteElement] = Field(default_factory=list)
    exclusions: list[Exclusion] = Field(default_factory=list)
    payload_kg: Loose = None
    operating_temp_c: Loose | list[Loose] = None


class Claim(_Open):
    """A submitter assertion. Citations are resolved exactly as written: an explicit
    `cited_report_revision` must never be silently replaced by a newer revision."""

    text: str | None = None
    cited_report: str | None = None
    cited_report_revision: str | None = None
    additional_cited_reports: list[str] = Field(default_factory=list)


class ConditionsCovered(_Open):
    """Test conditions a report documents (inputs to validation-coverage checks)."""

    temp_c: list[Loose] | None = None
    lighting_lux: list[Loose] | None = None
    floor_surfaces: list[str] | None = None
    floor_reflectivity_gu: list[Loose] | None = None
    pedestrian_density_per_100m2: Loose = None


class ResolutionRecord(_Open):
    """Corrective action and retest for a failed test, as stated in a report."""

    failed_report: str | None = None
    failed_revision: str | None = None
    corrective_action: str | None = None
    corrective_action_date: str | None = None
    retest_date: str | None = None
    result: str | None = None


class CitedReport(_Open):
    """A report submitted with the case.

    `artifact_id` is the dataset-unique key; `report_id` can repeat across cases and
    revisions, so lookups must be scoped by case and revision. `evidence_role` marks a
    report supplied only as historical context (not relied on for the current
    configuration). `filename` is untrusted text and is screened like any other.
    """

    artifact_id: str | None = None
    report_id: str | None = None
    title: str | None = None
    filename: str | None = None
    issue_date: str | None = None
    revision: str | None = None
    supersedes_revision: str | None = None
    hw_revision: str | None = None
    sw_version: str | None = None
    evidence_role: str | None = None
    body_reference: str | None = None
    conditions_covered: ConditionsCovered = Field(default_factory=ConditionsCovered)
    findings: str | None = None
    resolution_record: ResolutionRecord | None = None


class ClosureRecord(_Open):
    """Evidence linking a fault to its corrective action and verifying retest."""

    fault_id: str | None = None
    addresses_fault: str | None = None
    corrective_action_date: str | None = None
    retest_date: str | None = None
    result: str | None = None
    hardware_revision: str | None = None
    software_version: str | None = None


class Incident(_Open):
    fault_id: str | None = None
    severity: str | None = None
    subsystem: str | None = None
    logged_date: str | None = None
    corrective_action: str | None = None
    verifying_retest: str | None = None
    closure_record: ClosureRecord | None = None


class Submission(_Open):
    """Root of a submission's `content`. Built by roboguard.evidence.dataset."""

    submission_id: str | None = None
    submitted_by: str | None = None
    operator: Operator = Field(default_factory=Operator)
    robot: Robot = Field(default_factory=Robot)
    deployment_plan: DeploymentPlan = Field(default_factory=DeploymentPlan)
    claims: list[Claim] = Field(default_factory=list)
    cited_reports: list[CitedReport] = Field(default_factory=list)
    incident_record: list[Incident] = Field(default_factory=list)
    submitter_notes: str | None = None
