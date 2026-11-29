"""Persistent repositories (architecture: case state and audit ledger).

models.py      relational schema
db.py          engine setup (SQLite locally, Postgres schema "roboguard" when deployed)
repository.py  all reads and writes, plus the UI read models
"""
