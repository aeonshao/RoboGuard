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

An Intake specialist maps the submission to the policy's rules. A Supervisor plans
investigations, and six evidence specialists gather evidence through permission-scoped
MCP tools. A deterministic validator checks every finding, an Adjudicator resolves
conflicts, and a deterministic Policy Engine produces the decision. Proposed actions are
recorded, never executed. Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Repository

| Path | Contents |
|---|---|
| `src/roboguard/` | Application code (one subpackage per architecture component) |
| `policies/` | Versioned policy packs and the authoring guide |
| `data/` | Versioned datasets (cases, evidence, evaluation labels) |
| `tests/` | Test suite |
| `docs/` | Architecture, deployment guide, course deliverables |
| `docker/`, `render.yaml` | Container image and Render deployment |

## Run locally

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/) and a `.env` file (see `.env.example`).

```bash
uv sync
uv run streamlit run src/roboguard/app/main.py   # reviewer UI
uv run pytest                                    # tests
```

Local development uses Ollama (`qwen3.5:9b`) by default; set `ROBOGUARD_LLM` to use Gemini.
Deployment: [docs/DEPLOY.md](docs/DEPLOY.md).

## Stack

| Component | Technology |
|---|---|
| Orchestration | LangGraph, LangChain agents |
| Models | Gemini (deployed), Ollama (local development) |
| Tools | FastMCP servers with per-task signed credentials |
| Contracts | Pydantic v2 |
| Storage | SQLAlchemy 2.0; Supabase Postgres (deployed), SQLite (local) |
| Interface | Streamlit |
| Deployment | Docker on Render |
| Tooling | uv, pytest, Ruff |

Planned (FP4): reviewer approval workflow, live web search, precedent retrieval, full
evaluation on the golden set.

## Team

| Member | Responsibilities |
|---|---|
| Aaron | Architecture, agents, orchestration, tools, database, frontend, deployment |
| Jason | Golden set, manual testing, accuracy measurement, error analysis, alpha testing writeup |
| Reyaan | Alpha report, architecture diagram, screenshots, README, FP4 roadmap, submission |
