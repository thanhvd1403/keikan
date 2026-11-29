"""SQLite access.

Deliberately boring: no ORM, no connection pool, no thread-local state.
A connection per request costs microseconds and removes every threading hazard —
relevant because Starlette runs sync handlers in a threadpool.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import sqlite3
import time
from typing import Iterator

MIGRATIONS_DIR = pathlib.Path(__file__).with_name("migrations")

# 500 MB VM: keep the page cache small and let the OS cache the file.
CACHE_MB = 16


def db_path(explicit: str | os.PathLike[str] | None = None) -> pathlib.Path:
    raw = explicit or os.environ.get("KEIKAN_DB") or "var/keikan.db"
    return pathlib.Path(raw)


def connect(explicit: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    path = db_path(explicit)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute(f"PRAGMA cache_size=-{CACHE_MB * 1000}")
    return conn


@contextlib.contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit, short transaction. WAL means readers never block on this."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def applied_migrations(conn: sqlite3.Connection) -> set[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT"
    )
    return {row["key"] for row in conn.execute("SELECT key FROM schema_meta")}


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply pending .sql files in filename order. Returns the names applied."""
    done = applied_migrations(conn)
    ran: list[str] = []
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        marker = f"migration.{sql_file.name}"
        if marker in done:
            continue
        script = sql_file.read_text(encoding="utf-8")
        # NB: executescript issues an implicit COMMIT, so it must not run inside tx().
        conn.executescript(script)
        with tx(conn):
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                (marker, str(int(time.time()))),
            )
        ran.append(sql_file.name)
    return ran


def health(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT count(*) AS n FROM sqlite_master WHERE type='table'").fetchone()
    return {
        "db": str(db_path().resolve()),
        "tables": row["n"],
        "sqlite": sqlite3.sqlite_version,
        "journal": conn.execute("PRAGMA journal_mode").fetchone()[0],
        "ok": True,
    }
