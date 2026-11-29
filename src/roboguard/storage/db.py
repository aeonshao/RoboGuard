"""Database engine setup for SQLite (local) and Postgres (deployed).

Architecture placement: infrastructure under "Persistent repositories". On Postgres all
tables live in their own schema (default "roboguard") so a shared database such as a
Supabase project never mixes RoboGuard tables with others. Tables are created on startup;
schema migrations (Alembic) are deferred until the schema changes after release.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url

from roboguard.storage.models import Base

POSTGRES_SCHEMA = "roboguard"


def normalize_url(url: str) -> str:
    """Use the psycopg 3 driver for plain postgres:// / postgresql:// URLs."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def make_engine(url: str, *, schema: str = POSTGRES_SCHEMA) -> Engine:
    url = normalize_url(url)
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        if parsed.database and parsed.database != ":memory:":
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _foreign_keys(dbapi_conn, _):  # SQLite enforces foreign keys only when asked
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

        return engine
    engine = create_engine(url, pool_pre_ping=True).execution_options(
        schema_translate_map={None: schema}
    )
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    return engine


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)
