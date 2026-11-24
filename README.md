Tasks:
Aaron - System architecture, agent implementation, orchestration, tool integration, database, frontend, deployment, debugging
Jason - Golden set selection, manual testing, accuracy measurements, error analysis, alpha testing writeup
Reyaan - Alpha report, updated architecture diagram, screenshots, README, FP4 roadmap, submission preparation

Tech stack:
| Component | Technology | Reason |
|---|---|---|
| Language | Python | Simple LLM and data integration |
| Agent orchestration | LangGraph | Explicit agent routing and shared state |
| LLM | Existing course-approved model API | Avoid unnecessary provider integration |
| Structured outputs | Pydantic | Validate agent outputs and schemas |
| MCP server | FastMCP | Minimal tool server boilerplate |
| Frontend | Streamlit | Rapid functional web application |
| Database | SQLite | No external database configuration |
| Deployment | Docker on a hosted service with persistent storage | Reproducibility and public access |
| Testing | pytest | Simple component and integration tests |
