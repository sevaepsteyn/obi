"""``incidents.db``: every incident, what it asked for, and where the service had got to.

Kept for good. An incident is one JSON document beside the columns used for searching; the engine's
state and its effects are written in one transaction, so a restart resumes exactly where it was.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from obi.core.incidents.engine import CLOSED, HOUR, LIVE, Effect, Engine, Incident, Member, Sensor
from obi.core.storebase import StoreError, apply_schema

__all__ = ["INCIDENTS_FILE", "IncidentStore", "StoreError"]

INCIDENTS_FILE = "incidents.db"
#: A line can arrive live and again with the next log sync; collectors may be days behind.
SEEN_KEEP_US = 14 * 24 * HOUR
#: Finished incidents the engine still needs: to reopen, or to attach a late cause.
RECENT_US = 26 * HOUR

# Frozen v1 (see storebase.apply_schema): later changes are migrations, never edits.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id           TEXT PRIMARY KEY,
    first_us     INTEGER NOT NULL,
    changed_us   INTEGER NOT NULL,
    recovered_us INTEGER,
    announced_us INTEGER,
    state        TEXT NOT NULL,
    severity     TEXT NOT NULL,
    origin_kind  TEXT NOT NULL,
    origin       TEXT NOT NULL,
    cause        TEXT,
    body         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_incidents_first ON incidents (first_us);
CREATE TABLE IF NOT EXISTS effects (
    id       INTEGER PRIMARY KEY,
    at_us    INTEGER NOT NULL,
    incident TEXT NOT NULL,
    kind     TEXT NOT NULL,
    reason   TEXT NOT NULL,
    state    TEXT NOT NULL        -- 'silent': what would have been done
);
CREATE INDEX IF NOT EXISTS idx_effects_incident ON effects (incident, id);
CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, at_us INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS blind (
    from_us INTEGER PRIMARY KEY,
    to_us   INTEGER,
    reason  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service (name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


def _dump(incident: Incident) -> str:
    return json.dumps(asdict(incident), default=sorted)


def load_incident(body: str) -> Incident:
    raw = json.loads(body)
    members = {}
    for item, member in raw.pop("members").items():
        sensors = {name: Sensor(**s) for name, s in member.pop("sensors").items()}
        members[item] = Member(**{**member, "sites": tuple(member["sites"])}, sensors=sensors)
    raw["told"] = set(raw["told"])
    raw["behind"] = tuple(raw["behind"])
    raw["timeline"] = [(at, text) for at, text in raw["timeline"]]
    return Incident(**raw, members=members)


class IncidentStore:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        if readonly:
            self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            apply_schema(self.conn, _SCHEMA)
        self._saved: dict[str, str] = {}

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    # --- the service's own position --------------------------------------------------------

    def get(self, name: str) -> str | None:
        row = self.conn.execute("SELECT value FROM service WHERE name = ?", (name,)).fetchone()
        return str(row[0]) if row else None

    def put(self, name: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO service (name, value) VALUES (?, ?)",
                          (name, value))  # fmt: skip

    def is_seen(self, key: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM seen WHERE key = ?", (key,)).fetchone()
        return row is not None

    def mark_seen(self, events: Iterable[tuple[str, int]]) -> None:
        self.conn.executemany("INSERT OR IGNORE INTO seen (key, at_us) VALUES (?, ?)", events)

    def prune_seen(self, now_us: int) -> None:
        self.conn.execute("DELETE FROM seen WHERE at_us < ?", (now_us - SEEN_KEEP_US,))

    # --- incidents -------------------------------------------------------------------------

    def save(self, engine: Engine, effects: Iterable[tuple[int, Effect]], state: str) -> list[str]:
        """Write what changed; returns the ids written. Call inside :meth:`transaction`."""

        changed = []
        for i in engine.incidents:
            body = _dump(i)
            if self._saved.get(i.id) == body:
                continue
            self.conn.execute(
                "INSERT OR REPLACE INTO incidents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (i.id, i.first_us, i.changed_us, i.recovered_us, i.announced_us, i.state,
                 i.severity, i.origin_kind, i.origin, i.cause, body),
            )  # fmt: skip
            self._saved[i.id] = body
            changed.append(i.id)
        self.conn.executemany(
            "INSERT INTO effects (at_us, incident, kind, reason, state) VALUES (?, ?, ?, ?, ?)",
            [(at, e.incident, e.kind, e.reason, state) for at, e in effects],
        )
        self.put("probes", json.dumps(engine.dump_probes()))
        return changed

    def restore(self, engine: Engine, now_us: int) -> None:
        marks = ", ".join("?" * len(LIVE))
        rows = self.conn.execute(
            f"SELECT id, body FROM incidents WHERE state IN ({marks}) OR changed_us > ?"
            " ORDER BY id",
            (*LIVE, now_us - RECENT_US),
        ).fetchall()
        engine.incidents = [load_incident(body) for _, body in rows]
        self._saved = {str(i): str(body) for i, body in rows}
        last = self.conn.execute("SELECT MAX(id) FROM incidents").fetchone()[0]
        engine.next_number = int(last.split("-")[1]) + 1 if last else 1
        engine.load_probes(json.loads(self.get("probes") or "[]"))

    def forget(self, engine: Engine, now_us: int) -> None:
        """Drop finished incidents from memory once nothing can touch them; the file keeps them."""

        keep = [
            i for i in engine.incidents if i.state in LIVE or i.changed_us > now_us - RECENT_US
            or (i.state == CLOSED and (i.closed_us or 0) > now_us - RECENT_US)
        ]  # fmt: skip
        gone = {i.id for i in engine.incidents} - {i.id for i in keep}
        engine.incidents = keep
        for name in gone:
            self._saved.pop(name, None)

    # --- periods without sight -------------------------------------------------------------

    def blind_start(self, at_us: int, reason: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO blind VALUES (?, NULL, ?)", (at_us, reason))

    def blind_reason(self, reason: str) -> None:
        self.conn.execute("UPDATE blind SET reason = ? WHERE to_us IS NULL", (reason,))

    def blind_end(self, at_us: int) -> None:
        self.conn.execute("UPDATE blind SET to_us = ? WHERE to_us IS NULL", (at_us,))

    def blind_periods(self, since_us: int, until_us: int) -> list[tuple[int, int | None, str]]:
        return [
            (int(a), int(b) if b is not None else None, str(r))
            for a, b, r in self.conn.execute(
                "SELECT from_us, to_us, reason FROM blind WHERE from_us < ?"
                " AND (to_us IS NULL OR to_us > ?) ORDER BY from_us",
                (until_us, since_us),
            )
        ]

    def first_us(self) -> int | None:
        """When recording began."""

        started = self.get("started_us")
        return int(started) if started else None

    # --- reading back ----------------------------------------------------------------------

    def find(
        self,
        *,
        since_us: int,
        until_us: int,
        text: str | None = None,
        brief: bool = False,
        limit: int = 50,
    ) -> list[Incident]:
        """Newest first. ``text`` matches a site, link or device anywhere in the incident."""

        sql = (
            "SELECT body FROM incidents WHERE first_us < ? AND state <> 'merged'"
            " AND (first_us >= ? OR recovered_us >= ? OR state IN ('open', 'gathering'))"
        )
        params: list[object] = [until_us, since_us, since_us]
        if not brief:
            sql += " AND state <> 'blip'"
        rows = self.conn.execute(sql + " ORDER BY first_us DESC", params)
        found = []
        for (body,) in rows:
            incident = load_incident(body)
            if text and not _about(incident, text.lower()):
                continue
            found.append(incident)
            if len(found) >= limit:
                break
        return found

    def incident(self, name: str) -> Incident | None:
        row = self.conn.execute("SELECT body FROM incidents WHERE id = ?", (name,)).fetchone()
        return load_incident(row[0]) if row else None

    def effects(self, name: str) -> list[tuple[int, str, str, str]]:
        return [
            (int(at), str(kind), str(reason), str(state))
            for at, kind, reason, state in self.conn.execute(
                "SELECT at_us, kind, reason, state FROM effects WHERE incident = ? ORDER BY id",
                (name,),
            )
        ]


def _about(incident: Incident, text: str) -> bool:
    names = [incident.origin, *incident.behind, *incident.members]
    return any(text in name for name in names)
