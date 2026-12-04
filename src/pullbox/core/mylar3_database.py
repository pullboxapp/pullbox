"""Read-only connection policy for external Mylar SQLite databases."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def open_mylar_source(path: Path) -> sqlite3.Connection:
    """Return a caller-owned connection with schema trust disabled before use."""
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        # SQLite silently ignores unrecognized PRAGMAs.
        setting = connection.execute("PRAGMA trusted_schema").fetchone()
        if setting is None or setting[0] != 0:
            raise sqlite3.DatabaseError("Could not disable schema trust for the Mylar database")
    except sqlite3.Error:
        connection.close()
        raise
    return connection
