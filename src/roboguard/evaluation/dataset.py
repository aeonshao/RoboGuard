"""Loaders for a dataset release's evaluation-only files.

Architecture placement: "Evaluation and adoption gates". The harness uses these to
configure a run (reference date, evidence snapshot, split) and to score it against
labels. Values read here may be passed to the system only as trusted run
configuration (e.g. the reference date in CaseContext), never as agent-visible
content. See roboguard.evaluation for the import boundary.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from roboguard import config
from roboguard.contracts import Status

EVALUATION_CONFIG_FILE = "evaluation_config.json"
LABELS_FILE = "labels.jsonl"
MANIFEST_FILE = "case_manifest.jsonl"


class _Record(BaseModel):
    # Labels carry more detail than the harness reads today (annotations, pointers);
    # keep it so later scoring can use it without a schema change.
    model_config = ConfigDict(frozen=True, extra="allow")


class EvaluationConfig(_Record):
    """Trusted run configuration that pins a benchmark run."""

    policy_id: str
    policy_version: str
    profile: str
    reference_date: date
    evidence_snapshot_id: str
    mode: str
    golden_ids: list[str]


class CaseLabels(_Record):
    """Expected outcome for one case revision (rule-level, not subject-level)."""

    case_id: str
    revision: int
    policy_version: str
    review_status: str
    assessment_status: str
    highest_confirmed_tier: str | None
    primary_action: str
    requires_human_review: bool
    rule_statuses: dict[str, Status]
    submission_sha256: str


class CaseManifest(_Record):
    """Generation and split provenance for one case."""

    case_id: str
    split: str
    ambiguous: bool
    injection: bool
    seeded_violation: bool


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]


def load_evaluation_config(dataset_dir: Path | None = None) -> EvaluationConfig:
    path = (dataset_dir or config.dataset_dir()) / EVALUATION_CONFIG_FILE
    return EvaluationConfig.model_validate_json(path.read_text(encoding="utf-8"))


def load_labels(dataset_dir: Path | None = None) -> dict[str, CaseLabels]:
    rows = _jsonl((dataset_dir or config.dataset_dir()) / LABELS_FILE)
    return {r["case_id"]: CaseLabels.model_validate(r) for r in rows}


def load_manifest(dataset_dir: Path | None = None) -> dict[str, CaseManifest]:
    rows = _jsonl((dataset_dir or config.dataset_dir()) / MANIFEST_FILE)
    return {r["case_id"]: CaseManifest.model_validate(r) for r in rows}
