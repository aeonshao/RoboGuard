"""FP4 evaluation harness: baseline, run script, saved results and scoring.

Evaluation-only. No runtime module imports this package, and nothing in it is shown
to the reviewing agents. Only `score` reads golden labels.

    python -m roboguard.harness.run --system roboguard --runs 3
    python -m roboguard.harness.run --system baseline --runs 3
    python -m roboguard.harness.score eval_results/runs.csv
"""
