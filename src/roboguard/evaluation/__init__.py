"""Evaluation harness (docs/ARCHITECTURE.md, "Evaluation and adoption gates").

This package is the only code allowed to read evaluation-only dataset files (labels,
golden sets, manifests, evaluation config). It sits *outside* the review system:
nothing under roboguard.evidence, roboguard.policy, the agents, the workflow or the
UI may import it. A test enforces that boundary.
"""
