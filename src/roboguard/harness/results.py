"""The saved-results format shared by the run script and the scoring script.

One row per run (FP4 Evaluation step 4): case id, system, run number, model, verdict,
rules, whether the case was sent to a reviewer, tokens and seconds. A failed run is
saved too, with verdict "error" and the error message, and is scored as incorrect.

Verdicts use the golden-set vocabulary: "none", a tier id ("T1".."T4"), "unclear"
(the evidence did not settle the case) or "error" (the run failed).
"""

from __future__ import annotations

import csv
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

NONE = "none"
UNCLEAR = "unclear"
ERROR = "error"
TIERS = ("T1", "T2", "T3", "T4")
VERDICTS = (NONE, *TIERS, UNCLEAR, ERROR)

RULE_SEPARATOR = ";"


@dataclass(frozen=True)
class RunRow:
    case_id: str
    system: str  # "roboguard" or "baseline"
    run: int  # 1-based run number
    model: str
    verdict: str  # one of VERDICTS
    rules: tuple[str, ...]  # rules found broken, sorted
    sent_to_reviewer: bool
    tokens: int
    seconds: float
    error: str = ""  # failure message when verdict == "error"

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError(f"unknown verdict {self.verdict!r}; expected one of {VERDICTS}")
        if self.run < 1:
            raise ValueError(f"run numbers start at 1, got {self.run}")

    @property
    def key(self) -> tuple[str, str, int]:
        """Identifies a run, so a rerun after an outage replaces the failed row."""
        return (self.case_id, self.system, self.run)


COLUMNS = tuple(f.name for f in fields(RunRow))


def _to_csv(row: RunRow) -> dict[str, str]:
    d = asdict(row)
    d["rules"] = RULE_SEPARATOR.join(row.rules)
    d["sent_to_reviewer"] = "true" if row.sent_to_reviewer else "false"
    d["seconds"] = f"{row.seconds:.1f}"
    return {k: str(v) for k, v in d.items()}


def _from_csv(d: dict[str, str]) -> RunRow:
    rules = tuple(sorted(r for r in d["rules"].split(RULE_SEPARATOR) if r))
    return RunRow(
        case_id=d["case_id"],
        system=d["system"],
        run=int(d["run"]),
        model=d["model"],
        verdict=d["verdict"],
        rules=rules,
        sent_to_reviewer=d["sent_to_reviewer"].strip().lower() == "true",
        tokens=int(d["tokens"] or 0),
        seconds=float(d["seconds"] or 0),
        error=d.get("error", ""),
    )


def read_rows(path: Path) -> list[RunRow]:
    """All saved runs; an absent file means no runs yet."""
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return [_from_csv(d) for d in csv.DictReader(f)]


def write_rows(path: Path, rows: list[RunRow]) -> None:
    """Rewrite the file with `rows`, ordered by system, case and run.

    Writes a temporary file and then swaps it in, so an interruption mid-write can never
    leave a half-written results file: the old file stays until the new one is complete.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda r: (r.system, r.case_id, r.run))
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(_to_csv(r) for r in ordered)
    os.replace(temp, path)


def save_row(path: Path, row: RunRow) -> None:
    """Add one run, replacing any earlier row with the same case, system and run.

    Rewriting after every run means a crash or rate limit loses at most the run in progress.
    """
    kept = [r for r in read_rows(path) if r.key != row.key]
    write_rows(path, [*kept, row])
