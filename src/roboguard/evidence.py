"""Evidence access: loading dataset cases, the in-memory evidence store, JSON pointers and
the subject catalog.

Architecture: "Submission API and evidence gateway" and "Evidence repository". Only the
four runtime dataset files can be opened here; evaluation labels are unreachable. Every
lookup is keyed by (case_id, revision), and availability scenarios (simulated outages)
are applied here, on the server side.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from roboguard import config
from roboguard.mcp_auth import is_body_field

# ================================================================================== JSON pointers


def pointer(*parts: str | int) -> str:
    """Pointer from path parts, e.g. pointer("content", "robot", "model")."""
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


_MISSING = object()


def resolve(document: object, ptr: str) -> tuple[bool, object]:
    """(found, value) for an RFC 6901 pointer into nested dicts/lists. "" is the root."""
    if ptr == "":
        return True, document
    if not ptr.startswith("/"):
        return False, None
    node = document
    for raw in ptr[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict):
            node = node.get(part, _MISSING)
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return False, None
        if node is _MISSING:
            return False, None
    return True, node


# =========================================================== dataset loading (runtime files only)

CORPUS_FILE = "corpus.jsonl"
SUPPLEMENTAL_FILE = "supplemental_evidence.jsonl"  # discoverable internal records
EXTERNAL_FILE = "external_evidence.jsonl"  # frozen external-source replay
SCENARIOS_FILE = "tool_scenarios.jsonl"  # availability overrides; never shown to agents
RUNTIME_FILES = frozenset({CORPUS_FILE, SUPPLEMENTAL_FILE, EXTERNAL_FILE, SCENARIOS_FILE})
_ROW_KEYS = frozenset({"id", "revision", "content"})


class DatasetCase(BaseModel):
    """One submission revision as ingested. `raw` is the original corpus row, kept
    unmodified; malformed fields are evidence for the rules, never rejected here."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    revision: int
    raw: dict[str, Any]

    @property
    def content(self) -> dict[str, Any]:
        return self.raw["content"]

    @property
    def snapshot_id(self) -> str:
        """SHA-256 of the original row, canonicalized the same way the dataset release
        computes `submission_sha256`, so runtime and dataset hashes can be compared."""
        canonical = json.dumps(self.raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


def _open_runtime(name: str, dataset_dir: Path) -> Path:
    if name not in RUNTIME_FILES:
        raise PermissionError(f"{name!r} is not a runtime dataset file")
    return dataset_dir / name


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"{path}:{lineno}: invalid JSON") from e


def case_from_row(row: dict[str, Any]) -> DatasetCase:
    """Ingest one corpus row. Rejects rows carrying anything beyond id/revision/content,
    so a mislabeled release cannot smuggle evaluation fields into runtime objects."""
    extra = set(row) - _ROW_KEYS
    if extra:
        raise ValueError(f"case {row.get('id')}: unexpected top-level keys {sorted(extra)}")
    return DatasetCase(
        case_id=row["id"],
        revision=int(row["revision"]),
        raw=row,
    )


def load_records(name: str, dataset_dir: Path | None = None) -> list[dict[str, Any]]:
    """Raw rows of a non-corpus runtime file; empty if the release does not ship it."""
    path = _open_runtime(name, dataset_dir or config.dataset_dir())
    return list(_rows(path)) if path.is_file() else []


def load_cases(dataset_dir: Path | None = None) -> list[DatasetCase]:
    """Load every submission in a dataset release (defaults to the configured one)."""
    path = _open_runtime(CORPUS_FILE, dataset_dir or config.dataset_dir())
    cases = [case_from_row(r) for r in _rows(path)]
    keys = [(c.case_id, c.revision) for c in cases]
    if len(keys) != len(set(keys)):
        raise ValueError(f"{path}: duplicate (case_id, revision)")
    return cases


# ================================================================================= evidence store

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
        self._external = load_records(EXTERNAL_FILE, dataset_dir)  # frozen replay catalog
        self._live: dict[str, dict[str, Any]] = {}  # live retrieval snapshots, by source_id
        self._uploaded: set[CaseKey] = set()

    def add_case(self, case: DatasetCase) -> CaseKey:
        """Register an uploaded submission. Uploads carry no supplemental records or
        availability scenarios."""
        key = (case.case_id, case.revision)
        if key in self._cases:
            raise ValueError(f"case {key} already exists")
        self._cases[key] = case
        self._uploaded.add(key)
        return key

    def is_uploaded(self, key: CaseKey) -> bool:
        """Uploaded submissions use live external search; dataset cases use the replay."""
        return key in self._uploaded

    def add_live(self, record: dict[str, Any]) -> None:
        """Keep a live retrieval snapshot so citations to it resolve. Kept apart from the
        replay catalog, so live results never reach a dataset case's replay."""
        self._live[record["source_id"]] = record

    def live_by_url(self, url: str) -> dict[str, Any] | None:
        return next((r for r in self._live.values() if r["url"] == url), None)

    def case_keys(self) -> list[CaseKey]:
        return list(self._cases)

    def case(self, key: CaseKey) -> DatasetCase:
        return self._cases[key]

    def content(self, key: CaseKey) -> dict[str, Any]:
        return self._cases[key].content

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
        if artifact in self._live:
            return resolve(self._live[artifact], locator)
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


# ================================================================================ subject catalog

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
