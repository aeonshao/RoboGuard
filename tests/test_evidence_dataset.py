"""Runtime dataset adapter tests (evidence gateway ingestion)."""

import json

import pytest

from roboguard.evaluation.dataset import load_labels
from roboguard.evidence.dataset import RUNTIME_FILES, _open_runtime, case_from_row, load_cases


@pytest.fixture(scope="module")
def cases():
    return load_cases()


def test_loads_every_case_with_revision(cases):
    assert cases
    assert all(c.revision >= 1 for c in cases)


def test_snapshot_id_matches_dataset_hash(cases):
    labels = load_labels()
    for case in cases:
        assert case.snapshot_id == labels[case.case_id].submission_sha256, case.case_id


def test_evaluation_files_are_not_openable(tmp_path):
    for name in ("labels.jsonl", "golden.csv", "case_manifest.jsonl", "evaluation_config.json"):
        assert name not in RUNTIME_FILES
        with pytest.raises(PermissionError):
            _open_runtime(name, tmp_path)


def test_rows_with_extra_top_level_keys_are_rejected():
    with pytest.raises(ValueError, match="unexpected top-level keys"):
        case_from_row({"id": "x", "revision": 1, "content": {}, "seeded_tier": "T4"})


def test_runtime_objects_contain_no_label_vocabulary(cases):
    for case in cases:
        dumped = json.dumps(case.model_dump(mode="json"))
        for key in ("seeded_tier", "seeded_rules", "rule_statuses", "split", "labeler_a"):
            assert f'"{key}"' not in dumped, (case.case_id, key)


def test_malformed_values_are_preserved_not_rejected(cases):
    plans = [c.submission.deployment_plan for c in cases]
    assert any(isinstance(p.peak_pedestrian_density_per_100m2, str) for p in plans)
    assert any(p.max_gradient_pct is None for p in plans)
    assert any(c.submission.robot.software_version is None for c in cases)
    assert any(r.issue_date is None for c in cases for r in c.submission.cited_reports)


def test_new_dataset_fields_are_typed(cases):
    reports = [r for c in cases for r in c.submission.cited_reports]
    assert all(r.artifact_id for r in reports)
    assert len({r.artifact_id for r in reports}) == len(reports)
    assert any(r.resolution_record for r in reports)
    assert any(i.closure_record for c in cases for i in c.submission.incident_record)
    assert any(cl.cited_report_revision for c in cases for cl in c.submission.claims)
    exclusions = [e for c in cases for e in c.submission.deployment_plan.exclusions]
    assert exclusions and all(e.route_element for e in exclusions)


def test_legacy_exclusion_key_still_accepted():
    row = {
        "id": "x",
        "revision": 1,
        "content": {"deployment_plan": {"exclusions": [{"element": "Ramp B"}]}},
    }
    assert case_from_row(row).submission.deployment_plan.exclusions[0].route_element == "Ramp B"
