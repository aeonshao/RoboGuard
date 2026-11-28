"""Runtime adapter for a dataset release: the only path from data/ into the system.

Architecture placement: "Submission API and evidence gateway", the ingestion side.
It plays the part of the submission API for the offline corpus: it reads submissions,
preserves the raw record, and computes the hash that becomes the case's
evidence_snapshot_id.

Isolation guarantee: this module can only open files named in RUNTIME_FILES. Labels,
golden sets, manifests and migration logs are evaluation-only and are reachable
solely through roboguard.evaluation, which no agent-facing component imports. This
is the architecture's "corpus adapter with evaluation labels stripped".

Supplemental evidence, external replay records and tool scenarios are also runtime
files, but only roboguard.evidence.store reads them, and specialists reach them solely
through scoped MCP tools.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from roboguard import config
from roboguard.evidence.submission import Submission

CORPUS_FILE = "corpus.jsonl"
SUPPLEMENTAL_FILE = "supplemental_evidence.jsonl"  # discoverable internal records
EXTERNAL_FILE = "external_evidence.jsonl"  # frozen external-source replay
SCENARIOS_FILE = "tool_scenarios.jsonl"  # availability overrides; never shown to agents
RUNTIME_FILES = frozenset({CORPUS_FILE, SUPPLEMENTAL_FILE, EXTERNAL_FILE, SCENARIOS_FILE})
_ROW_KEYS = frozenset({"id", "revision", "content"})


class DatasetCase(BaseModel):
    """One submission revision as ingested from a dataset release.

    Architecture: the gateway's ingestion record. `raw` is the original row, kept
    unmodified as the immutable original; `submission` is the typed view tools use.
    """

    model_config = ConfigDict(frozen=True)

    case_id: str
    revision: int
    raw: dict[str, Any]
    submission: Submission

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
        submission=Submission.model_validate(row["content"]),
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
