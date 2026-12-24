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
_MIGRATIONS = (
    # v2 (feature 152): what obi would like to remember, waiting for the operator's yes.
    """
    CREATE TABLE suggestions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, text TEXT NOT NULL, until TEXT,
        why TEXT NOT NULL, source TEXT NOT NULL, created_us INTEGER NOT NULL, sent_us INTEGER,
        decided_us INTEGER, decided_by TEXT, decision TEXT, fact_id INTEGER
    );
    CREATE INDEX idx_suggestions_key ON suggestions (key, id);
    """,
)
DAY_US = 86_400_000_000
WAIT_US = 14 * DAY_US
QUIET_US = 60 * DAY_US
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


@dataclass(frozen=True)
class Suggestion:
    id: int
    key: str
    text: str
    until: str | None
    why: str
    source: str
    created_us: int
    sent_us: int | None = None
    decided_us: int | None = None
    decided_by: str | None = None
    decision: str | None = None
    fact_id: int | None = None

    @property
    def name(self) -> str:
        return f"S{self.id}"


_SUGGESTED = (
    "id, key, text, until, why, source, created_us, sent_us, decided_us, decided_by, decision,"
    " fact_id"
)


class AlreadyAnswered(Exception):
    """Somebody else answered this suggestion first."""


class MemoryStore:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        if readonly:
            self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
            self._conn.execute("PRAGMA journal_mode=WAL")
            apply_schema(self._conn, _SCHEMA, _MIGRATIONS)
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
        suggestion: int | None = None,
    ) -> Fact:
        """Add a fact; the one it replaces, or the suggestion it answers, ends in the same step."""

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
            if suggestion is not None and not self.answer(
                suggestion, "yes", by=said_by, now_us=now_us, fact=number
            ):
                raise AlreadyAnswered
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

    # --- suggestions (feature 152) ---------------------------------------------------------------

    def suggest(
        self,
        key: str,
        text: str,
        *,
        until: str | None,
        why: str,
        source: str,
        now_us: int,
        today: str,
    ) -> Suggestion | None:
        """Keep a suggestion, or ``None`` when the same thing was suggested too recently."""

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if self._quiet(key, now_us, today):
                self._conn.execute("ROLLBACK")
                return None
            cursor = self._conn.execute(
                "INSERT INTO suggestions (key, text, until, why, source, created_us)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (key, text, until, why, source, now_us),
            )
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return Suggestion(int(cursor.lastrowid or 0), key, text, until, why, source, now_us)

    def _quiet(self, key: str, now_us: int, today: str) -> bool:
        row = self._conn.execute(
            f"SELECT {_SUGGESTED} FROM suggestions WHERE key = ? ORDER BY id DESC LIMIT 1", (key,)
        ).fetchone()
        if row is None:
            return False
        last = Suggestion(*row)
        fact = self.get(last.fact_id) if last.fact_id is not None else None
        if fact is not None and fact.ended_us is None:
            return fact.until is None or fact.until >= today  # once it has run out, ask again
        since = (fact.ended_us if fact else None) or last.decided_us or last.created_us
        return now_us - since < QUIET_US

    def waiting(self, now_us: int) -> list[Suggestion]:
        rows = self._conn.execute(
            f"SELECT {_SUGGESTED} FROM suggestions WHERE decision IS NULL AND created_us > ?"
            " ORDER BY id",
            (now_us - WAIT_US,),
        )
        return [Suggestion(*row) for row in rows]

    def suggestions(self) -> list[Suggestion]:
        rows = self._conn.execute(f"SELECT {_SUGGESTED} FROM suggestions ORDER BY id")
        return [Suggestion(*row) for row in rows]

    def answer(
        self, number: int, decision: str, *, by: str, now_us: int, fact: int | None = None
    ) -> bool:
        cursor = self._conn.execute(
            "UPDATE suggestions SET decision = ?, decided_by = ?, decided_us = ?, fact_id = ?"
            " WHERE id = ? AND decision IS NULL AND created_us > ?",
            (decision, by, now_us, fact, number, now_us - WAIT_US),
        )
        return cursor.rowcount > 0

    def last_sent_us(self) -> int | None:
        row = self._conn.execute("SELECT MAX(sent_us) FROM suggestions").fetchone()
        return row[0] if row else None

    def mark_sent(self, numbers: list[int], at_us: int | None) -> None:
        self._conn.executemany(
            "UPDATE suggestions SET sent_us = ? WHERE id = ?", [(at_us, n) for n in numbers]
        )
