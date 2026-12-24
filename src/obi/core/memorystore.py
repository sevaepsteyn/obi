"""``memory.db``: what the operator told obi (feature 149). Forgotten facts are kept."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from obi.core.storebase import StoreError, apply_schema

__all__ = ["Fact", "MemoryStore", "StoreError"]

# Frozen v1 (see storebase.apply_schema): later changes are migrations, never edits.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    text        TEXT NOT NULL,
    said_by     TEXT NOT NULL,
    surface     TEXT NOT NULL,
    created_us  INTEGER NOT NULL,
    until       TEXT,                -- the last local day it holds, ISO; empty: no end
    ended_us    INTEGER,
    ended_by    TEXT,
    replaced_by INTEGER
);
"""
_COLUMNS = "id, text, said_by, surface, created_us, until, ended_us, ended_by, replaced_by"


@dataclass(frozen=True)
class Fact:
    id: int
    text: str
    said_by: str
    surface: str
    created_us: int
    until: str | None = None
    ended_us: int | None = None
    ended_by: str | None = None
    replaced_by: int | None = None

    @property
    def name(self) -> str:
        return f"M{self.id}"


class MemoryStore:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        if readonly:
            self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
            self._conn.execute("PRAGMA journal_mode=WAL")
            apply_schema(self._conn, _SCHEMA)
            path.chmod(0o600)

    def close(self) -> None:
        self._conn.close()

    def in_use(self, today: str) -> list[Fact]:
        rows = self._conn.execute(
            f"SELECT {_COLUMNS} FROM facts WHERE ended_us IS NULL"
            " AND (until IS NULL OR until >= ?) ORDER BY id",
            (today,),
        )
        return [Fact(*row) for row in rows]

    def everything(self) -> list[Fact]:
        return [Fact(*r) for r in self._conn.execute(f"SELECT {_COLUMNS} FROM facts ORDER BY id")]

    def get(self, number: int) -> Fact | None:
        row = self._conn.execute(f"SELECT {_COLUMNS} FROM facts WHERE id = ?", (number,)).fetchone()
        return Fact(*row) if row else None

    def save(
        self,
        text: str,
        *,
        said_by: str,
        surface: str,
        now_us: int,
        until: str | None = None,
        replaces: int | None = None,
    ) -> Fact:
        """Add a fact, ending the one it replaces in the same step."""

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._conn.execute(
                "INSERT INTO facts (text, said_by, surface, created_us, until)"
                " VALUES (?, ?, ?, ?, ?)",
                (text, said_by, surface, now_us, until),
            )
            number = int(cursor.lastrowid or 0)
            if replaces is not None:
                self._conn.execute(
                    "UPDATE facts SET ended_us = ?, ended_by = ?, replaced_by = ?"
                    " WHERE id = ? AND ended_us IS NULL",
                    (now_us, said_by, number, replaces),
                )
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return Fact(number, text, said_by, surface, now_us, until)

    def forget(self, number: int, *, by: str, now_us: int) -> bool:
        cursor = self._conn.execute(
            "UPDATE facts SET ended_us = ?, ended_by = ? WHERE id = ? AND ended_us IS NULL",
            (now_us, by, number),
        )
        return cursor.rowcount > 0
