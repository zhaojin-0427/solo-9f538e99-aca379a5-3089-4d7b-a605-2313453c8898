"""SQLite engine / session setup."""
from __future__ import annotations

import os

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

DB_PATH = os.environ.get("DB_PATH", "/data/kitchen.db")

# A generous busy timeout lets concurrent packing requests queue for the single
# SQLite writer instead of failing immediately; WAL keeps readers unblocked.
BUSY_TIMEOUT_MS = int(os.environ.get("SQLITE_BUSY_TIMEOUT_MS", "15000"))

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False, "timeout": BUSY_TIMEOUT_MS / 1000},
    future=True,
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    cur = dbapi_conn.cursor()
    cur.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    try:
        cur.execute("PRAGMA journal_mode = WAL")
    except Exception:  # noqa: BLE001 - another connection may hold the mode switch
        pass
    cur.execute("PRAGMA foreign_keys = ON")
    cur.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    # Import models so that they register on Base before create_all.
    from app import models  # noqa: F401

    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    _migrate_existing_db()

    # Ensure the single ledger-lock row exists (used to take the write lock).
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT OR IGNORE INTO ledger_lock (id, touch_count) VALUES (1, 0)"
        ))


def _migrate_existing_db() -> None:
    """Add columns introduced after an existing SQLite file was created."""
    with engine.begin() as conn:
        columns = {
            row[1] for row in conn.execute(text("PRAGMA table_info(pack_refs)"))
        }
        if columns and "grams" not in columns:
            conn.execute(text("ALTER TABLE pack_refs ADD COLUMN grams INTEGER"))
