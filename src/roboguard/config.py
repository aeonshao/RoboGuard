"""Deployment configuration: where policy packs and datasets live.

Architecture placement: cross-cutting. Every path can be overridden by environment
variable so a hosted deployment can point at mounted storage instead of the repo.

Directory conventions (both are immutable, versioned releases):
    policies/<policy_id>/<version>/policy.md
    data/<dataset_version>/...       one self-contained dataset release

Runtime vs. evaluation-only files inside a dataset release are separated in code:
runtime loaders live in roboguard.evidence, evaluation loaders in
roboguard.evaluation. Agents must only ever reach the former.
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

POLICY_DIR = Path(os.environ.get("ROBOGUARD_POLICY_DIR", REPO_ROOT / "policies"))
DATA_DIR = Path(os.environ.get("ROBOGUARD_DATA_DIR", REPO_ROOT / "data"))
DATASET_VERSION = os.environ.get("ROBOGUARD_DATASET_VERSION", "1.1.0")


def dataset_dir(version: str = DATASET_VERSION) -> Path:
    return DATA_DIR / version
