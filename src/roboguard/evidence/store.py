"""In-memory evidence repository for one dataset release.

Architecture placement: "Evidence repository" behind the evidence gateway. Read by the
RoboGuard and External MCP servers only; agents never hold a store reference. Every
lookup is keyed by (case_id, revision) because report IDs repeat across cases.

Availability scenarios (tool_scenarios.jsonl) are applied here, server-side, so a
simulated outage is indistinguishable from a real one to the caller.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from roboguard.evidence.dataset import (
    EXTERNAL_FILE,
    SCENARIOS_FILE,
    SUPPLEMENTAL_FILE,
    DatasetCase,
    load_cases,
    load_records,
)
from roboguard.evidence.pointer import resolve
from roboguard.mcp.permissions import is_body_field

CaseKey = tuple[str, int]

UNAVAILABLE = "UNAVAILABLE"


class EvidenceStore:
    """incident_scope_complete: whether a case's incident record is the operator's full
    history for the model. True for the frozen replay dataset; a live deployment must
    set it from the source system's completeness guarantee."""

    def __init__(self, dataset_dir: Path | None = None, *, incident_scope_complete: bool = True):
        self.incident_scope_complete = incident_scope_complete
        self._cases: dict[CaseKey, DatasetCase] = {
            (c.case_id, c.revision): c for c in load_cases(dataset_dir)
        }
        self._supplemental: dict[CaseKey, list[dict[str, Any]]] = defaultdict(list)
        for r in load_records(SUPPLEMENTAL_FILE, dataset_dir):
            self._supplemental[(r["case_id"], r["revision"])].append(r)
        self._scenarios: dict[CaseKey, list[dict[str, Any]]] = defaultdict(list)
        for r in load_records(SCENARIOS_FILE, dataset_dir):
            self._scenarios[(r["case_id"], r["revision"])].append(r)
        self._external = load_records(EXTERNAL_FILE, dataset_dir)

    def add_case(self, case: DatasetCase) -> CaseKey:
        """Register an uploaded submission. Uploads carry no supplemental records or
        availability scenarios."""
        key = (case.case_id, case.revision)
        if key in self._cases:
            raise ValueError(f"case {key} already exists")
        self._cases[key] = case
        return key

    def case_keys(self) -> list[CaseKey]:
        return list(self._cases)

    def case(self, key: CaseKey) -> DatasetCase:
        return self._cases[key]

    def content(self, key: CaseKey) -> dict[str, Any]:
        return self._cases[key].raw["content"]

    def submitted_report(self, key: CaseKey, artifact_id: str) -> tuple[int, dict] | None:
        """(index in cited_reports, raw report) for a report submitted with the case."""
        for i, r in enumerate(self.content(key).get("cited_reports") or []):
            if r.get("artifact_id") == artifact_id:
                return i, r
        return None

    def supplemental(self, key: CaseKey) -> list[dict[str, Any]]:
        return self._supplemental.get(key, [])

    def external(self) -> list[dict[str, Any]]:
        return self._external

    def report_body_readable(self, key: CaseKey, report: dict[str, Any]) -> bool:
        """A submitted report's content (anything beyond metadata) can be retrieved."""
        has_body = any(is_body_field(k) for k in report)
        return has_body and not self.is_unavailable(key, "report_fetch", report.get("artifact_id"))

    def resolve(self, key: CaseKey, artifact: str, locator: str) -> tuple[bool, Any]:
        """(found, value) for an evidence reference: 'submission' points into the corpus
        row; otherwise the artifact is a supplemental record or external source ID."""
        if artifact == "submission":
            return resolve(self.case(key).raw, locator)
        for record in self.supplemental(key):
            if record.get("artifact_id") == artifact:
                return resolve(record, locator)
        for record in self._external:
            if record.get("source_id") == artifact:
                return resolve(record, locator)
        return False, None

    def is_unavailable(self, key: CaseKey, tool: str, artifact_id: str | None = None) -> bool:
        """True if a scenario forces `tool` (optionally for one artifact) to be unavailable."""
        for s in self._scenarios.get(key, []):
            if (
                s.get("outcome") == UNAVAILABLE
                and tool in s.get("tool", "").split("/")
                and (s.get("artifact_id") is None or s.get("artifact_id") == artifact_id)
            ):
                return True
        return False
