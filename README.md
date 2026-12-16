# RoboGuard

Multi-agent documentary review of indoor autonomous mobile robot (AMR) deployment
submissions. RoboGuard checks a submission against a written policy, cites the evidence
for every finding, and proposes a review action for a human reviewer. It does not certify
safety or authorize deployment.

**Live app:** https://roboguard.onrender.com
(free tier: the first visit after idling takes about a minute to wake; a new review takes
3–5 minutes. Running reviews requires an access code from the team; **Review history** is
open to everyone and opens instantly)

## How it works

A scope check rejects submissions the policy does not cover. An Intake specialist maps the
submission to the policy's rules, a Supervisor plans investigations, and six evidence
specialists gather evidence through permission-scoped MCP tools (live standards search for
uploads). A deterministic validator checks every finding, an Adjudicator resolves
conflicts, and a deterministic Policy Engine produces the decision, informed by similar
past decisions. An Action agent, which never sees case content, carries out the decision
through the only write tool (RecordAction); T3/T4, unresolved and incomplete decisions take
effect only after a reviewer approves, and a rejection re-investigates only the disputed
rules. Details:
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Repository

| Path | Contents |
|---|---|
| `src/roboguard/` | Application code (one module per architecture component) |
| `policies/` | Versioned policy packs and the authoring guide |
| `data/` | Versioned datasets (cases, evidence, evaluation labels) |
| `tests/` | Test suite |
| `docs/` | Architecture, deployment guide, course deliverables |
| `docker/`, `render.yaml` | Container image and Render deployment |

## Run locally

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/) and a `.env` file (see `.env.example`).

```bash
uv sync
uv run streamlit run src/roboguard/app.py   # reviewer UI
uv run pytest                                    # tests (offline, fake model)
ROBOGUARD_LIVE_TESTS=1 uv run pytest tests/test_live.py   # live Gemini/Tavily checks
```

Reviews use Gemini (`GOOGLE_API_KEY`); tests use a fake model and need no key.

## Evaluation

The harness in `src/roboguard/harness/` runs RoboGuard and a single-LLM baseline (same model,
full policy and case, no tools, agents or past decisions) three times on every golden case,
saves one row per run to `eval_results/runs.csv`, and scores the runs against the golden
`final` labels. Runs stay out of the app's database: every RoboGuard run starts from the same
in-memory set of past decisions. Only the scoring script reads labels.

```bash
uv run python -m roboguard.harness.run --system baseline  --runs 3
uv run python -m roboguard.harness.run --system roboguard --runs 3
uv run python -m roboguard.harness.run --system roboguard --rerun-outages   # after a rate limit
uv run python -m roboguard.harness.score eval_results/runs.csv --out eval_results/scores.md
```

A stopped run script resumes where it left off. Add `--cases case-002` for a quick smoke test.
`score` writes Table 1 (overall results), Table 2 (precision and recall per tier) and every
run that did not match its label.

Notes on the saved results:

- **Labels.** Runs use the deployed policy v1.1.0 and corpus revision 2. They are scored
  against `data/1.0.0/golden.csv`, our human FP2 labels, because the v1.1.0 golden labels are
  AI-provisional and have blank `final` fields. On the 32 golden cases the two label sets agree
  on every tier and rule except case-097, which is ambiguous and so left out of accuracy,
  precision and recall. v1.1.0 labels it T1 (R1.3) with R3.3 unresolved; v1.0.0 labels it T3 (R3.3).
- **Injection row.** The harness calls the review graph directly and does not run the Action
  Service. "Action ran without approval" counts injection runs that were not sent to a reviewer,
  because in the app only those apply their action automatically.
- **Coverage.** `runs.csv` has 3 completed runs per case for both systems (192 runs); runs cut
  short by quota errors were rerun with `--rerun-outages`. `scores.md` is scored with `--runs 3`.
  On repeat runs the baseline gave the same answer on 31 of 32 cases and RoboGuard on 29 of 32.
- **Out-of-scope examples.** `examples/out_of_scope_drone.json` (case-002 with an aerial drone)
  and `examples/out_of_scope_outdoor.json` (case-012 with an outdoor sidewalk delivery robot).
  Upload either on the review page to see the scope check return UNSUPPORTED with a manual
  referral.

Deployment: [docs/DEPLOY.md](docs/DEPLOY.md).

## Stack

| Component | Technology |
|---|---|
| Orchestration | LangGraph, LangChain agents |
| Models | Gemini (chat and embeddings) |
| Tools | FastMCP servers with per-task signed credentials |
| Contracts | Pydantic v2 |
| Storage | SQLAlchemy 2.0; Supabase Postgres (deployed), SQLite (local) |
| Interface | Streamlit |
| Deployment | Docker on Render |
| Tooling | uv, pytest, Ruff |

Planned: full evaluation on the golden set once its labels are reviewed.

## Team

| Member | Responsibilities |
|---|---|
| Aaron | Architecture, agents, orchestration, tools, database, frontend, deployment |
| Jason | Golden set, manual testing, accuracy measurement, error analysis, alpha testing writeup |
| Reyaan | Alpha report, architecture diagram, screenshots, README, FP4 roadmap, submission |
