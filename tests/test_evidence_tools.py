"""Evidence loading, deterministic tools and the evaluation-data boundary."""

import ast
import json
from pathlib import Path

import pytest

from roboguard.evaluation import load_labels
from roboguard.evidence import RUNTIME_FILES, _open_runtime, case_from_row, load_cases
from roboguard.tools import (
    DatedEvent,
    check_chronology,
    check_revision,
    compare_quantity,
    coverage_check,
    spec_check,
)

# =============================================================================== evidence dataset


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
    plans = [c.content["deployment_plan"] for c in cases]
    assert any(isinstance(p.get("peak_pedestrian_density_per_100m2"), str) for p in plans)
    assert any(p.get("max_gradient_pct") is None for p in plans)
    assert any(c.content["robot"].get("software_version") is None for c in cases)
    reports = [r for c in cases for r in c.content["cited_reports"]]
    assert any(r.get("issue_date") is None for r in reports)


def test_report_artifact_ids_are_unique(cases):
    reports = [r for c in cases for r in c.content["cited_reports"]]
    assert all(r.get("artifact_id") for r in reports)
    assert len({r["artifact_id"] for r in reports}) == len(reports)


# ========================================================================================== tools

# ============================================================================ compare_quantity


@pytest.mark.parametrize(
    ("args", "satisfied"),
    [
        ((38, "mm", "<=", 4, "cm"), True),
        ((0.42, "m", "<", 420, "mm"), False),
        ((420, "mm", "==", 0.42, "m"), True),  # float artefacts absorbed
        ((32, "F", "==", 0, "C"), True),
        ((300, "lb", "<=", 136, "kg"), False),  # 300 lb = 136.08 kg
        ((5.76, "km/h", "==", 1.6, "m/s"), True),
    ],
)
def test_compare_quantity_converts_units(args, satisfied):
    assert compare_quantity(*args).satisfied is satisfied


def test_compare_quantity_rejects_incompatible_or_unknown_units():
    with pytest.raises(ValueError, match="cannot compare"):
        compare_quantity(1, "m", "<", 1, "kg")
    with pytest.raises(ValueError, match="unsupported unit"):
        compare_quantity(1, "furlong", "<", 1, "m")


# ============================================================================ check_chronology


def _events(*dates):
    return [DatedEvent(label=f"e{i}", date=d) for i, d in enumerate(dates)]


@pytest.mark.parametrize(
    ("dates", "overall"),
    [
        (("2026-04-02", "2026-04-10", "2026-04-30"), "ORDERED"),
        (("2026-04-02", "2026-05-10", "2026-04-30"), "VIOLATED"),
        (("2026-04-02", "2026-04-02"), "UNDETERMINED"),
        (("2026-04-02", "late April"), "UNDETERMINED"),
        (("2026-04-02", "unknown", "2026-01-01"), "UNDETERMINED"),  # unparseable blocks the pair
    ],
)
def test_chronology(dates, overall):
    assert check_chronology(_events(*dates)).overall == overall


def test_chronology_needs_two_events():
    with pytest.raises(ValueError):
        check_chronology(_events("2026-01-01"))


# ============================================================================ case checks

CONTENT = {
    "robot": {
        "hardware_revision": "C2",
        "software_version": "4.2.1",
        "documented_limits": {
            "max_gradient_pct": 8.0,
            "max_floor_gap_mm": 20,
            "max_payload_kg": 180,
            "min_turning_clearance_mm": 1400,
            "operating_temp_c": [2, 40],
        },
    },
    "deployment_plan": {
        "max_gradient_pct": 9.5,
        "payload_kg": "about 120",
        "operating_temp_c": 18,
        "peak_pedestrian_density_per_100m2": 6,
        "floor_surfaces": ["sealed concrete", "Epoxy Coating", "rubber mat"],
        "route_elements": [
            {"name": "Ramp B", "gradient_pct": 9.5, "floor_gap_mm": 10},
            {"name": "Aisle", "gradient_pct": 0.5, "turning_clearance_mm": 1200},
        ],
        "exclusions": [{"route_element": "ramp b", "enforcement": "badge gate"}],
    },
    "cited_reports": [
        {
            "artifact_id": "a1",
            "report_id": "VR-1",
            "revision": "A",
            "hw_revision": "C2",
            "sw_version": "4.2.0",
            "conditions_covered": {
                "temp_c": [5, 35],
                "floor_surfaces": ["sealed concrete", "epoxy coating"],
                "pedestrian_density_per_100m2": 4,
            },
        },
        {"artifact_id": "a2", "report_id": "VR-1", "revision": "B", "supersedes_revision": "A"},
    ],
}


def _by(rows, **kw):
    return next(r for r in rows if all(getattr(r, k) == v for k, v in kw.items()))


def test_spec_check():
    rows = spec_check(CONTENT)
    assert _by(rows, parameter="max_gradient_pct", subject="deployment_plan").result == "OUTSIDE"
    assert _by(rows, parameter="payload_kg").result == "NOT_COMPARABLE"  # text is not guessed
    assert _by(rows, parameter="operating_temp_c").result == "WITHIN"
    ramp = _by(rows, parameter="gradient_pct", subject="route_element:Ramp B")
    assert ramp.result == "OUTSIDE"
    assert ramp.declared_exclusion_pointer == "/content/deployment_plan/exclusions/0"
    assert ramp.proposed_pointer == "/content/deployment_plan/route_elements/0/gradient_pct"
    turn = _by(rows, parameter="turning_clearance_mm")
    assert (turn.result, turn.declared_exclusion_pointer) == ("OUTSIDE", None)
    assert not [r for r in rows if r.parameter == "max_speed_ms"]  # absent on both sides


def test_coverage_check():
    items = coverage_check(CONTENT, readable={"a1"})
    assert {i.artifact_id for i in items} == {"a1"}  # unreadable a2 skipped
    assert _by(items, parameter="operating_temp_c").result == "COVERED"
    assert _by(items, parameter="peak_pedestrian_density_per_100m2").result == "NOT_COVERED"
    assert _by(items, parameter="floor_surface:Epoxy Coating").result == "COVERED"
    assert _by(items, parameter="floor_surface:rubber mat").result == "NOT_COVERED"
    assert not [i for i in items if i.parameter == "lighting_lux"]  # plan declares none


def test_check_revision():
    r = check_revision(CONTENT, "a1")
    assert (r.hardware.result, r.software.result) == ("MATCH", "MISMATCH")
    assert r.superseded_by == ("a2",)
    assert check_revision(CONTENT, "a2").hardware.result == "UNDETERMINED"
    assert check_revision(CONTENT, "missing") is None


# ================================================================================ import boundary

SRC = Path(__file__).resolve().parents[1] / "src" / "roboguard"


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


EVALUATION_ONLY = ("roboguard.evaluation", "roboguard.harness")


def _is_evaluation_only(path: Path) -> bool:
    rel = path.relative_to(SRC)
    return rel.name == "evaluation.py" or rel.parts[0] == "harness"


def test_runtime_code_never_imports_evaluation():
    offenders = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if not _is_evaluation_only(p) and any(m.startswith(EVALUATION_ONLY) for m in _imports(p))
    ]
    assert not offenders, offenders
