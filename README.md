Tasks:
Aaron - System architecture, agent implementation, orchestration, tool integration, database, frontend, deployment, debugging
Jason - Golden set selection, manual testing, accuracy measurements, error analysis, alpha testing writeup
Reyaan - Alpha report, updated architecture diagram, screenshots, README, FP4 roadmap, submission preparation

| Component | Technology | Reason |
|---|---|---|
| Language | Python 3.12 | Mature ecosystem and broad library compatibility |
| Agent orchestration | LangGraph | Dynamic routing, parallel execution, checkpointing, human-in-the-loop workflows |
| LLM | Course-approved model API | Avoid unnecessary provider integration and expenses |
| Structured outputs | Pydantic v2 | Typed data contracts and runtime validation |
| Policy management | Markdown + PyYAML | Human-readable policies and machine-readable metadata |
| MCP server | FastMCP | Minimal tool server boilerplate |
| External verification | Course-provided MCP server, if available | External search and evidence retrieval |
| Frontend | Streamlit | Rapid development of an interactive reviewer dashboard |
| Database | SQLite locally; PostgreSQL if cloud persistence is required | Simple development with a clear migration path |
| Database abstraction | SQLAlchemy 2.0 | Decouple application logic from database implementation |
| Workflow persistence | LangGraph Checkpointer | Pause, resume, and recover investigations |
| RAG embeddings | Sentence Transformers | Free, locally generated embeddings |
| Vector similarity search | NumPy | Lightweight retrieval without a dedicated vector database |
| Deployment | Streamlit Community Cloud | Free hosting with GitHub integration |
| Containerization | Docker | Reproducible local execution and portable deployment |
| Dependency management | uv | Fast dependency resolution and reproducible environments |
| Testing | pytest + pytest-asyncio | Synchronous and asynchronous component testing |
| Code quality | Ruff | Fast linting and formatting |
| Logging | Python `logging` + structured execution traces | Auditable investigations without paid observability services |
| CI/CD | GitHub Actions | Automated testing before merging code |
