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
