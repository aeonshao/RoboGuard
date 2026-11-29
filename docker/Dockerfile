# RoboGuard reviewer app: Streamlit UI with in-process MCP servers.
# Build from the repo root:  docker build -f docker/Dockerfile -t roboguard .
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.16 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

RUN useradd --create-home --uid 10001 app && mkdir /app && chown app /app
WORKDIR /app
USER app

# Dependencies first so code changes do not invalidate this layer.
COPY --chown=app pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY --chown=app src ./src
COPY --chown=app policies ./policies
# Runtime dataset files only: labels, golden sets and manifests are never shipped.
COPY --chown=app data/1.1.0 ./data/1.1.0
RUN uv sync --frozen --no-dev

# Deployment settings (not secrets). A platform variable with the same name overrides
# these. Secrets are never baked in: GOOGLE_API_KEY and ROBOGUARD_DATABASE_URL must be
# provided by the platform.
ENV PATH="/app/.venv/bin:$PATH" \
    PORT=8501 \
    ROBOGUARD_ENV=deploy \
    ROBOGUARD_LLM=google_genai:gemini-3.5-flash-lite \
    ROBOGUARD_LLM_RPM=14 \
    ROBOGUARD_REFERENCE_DATE=2026-11-27 \
    ROBOGUARD_ALLOW_DRAFT_POLICY=true
EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/_stcore/health')"

CMD ["sh", "-c", "exec streamlit run src/roboguard/app/main.py --server.port \"$PORT\" --server.address 0.0.0.0 --server.headless true --browser.gatherUsageStats false"]
