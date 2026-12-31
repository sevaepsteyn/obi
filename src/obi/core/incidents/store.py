"""``incidents.db``: every incident, what it asked for, and where the service had got to.

Kept for good. An incident is one JSON document beside the columns used for searching; the engine's
state and its effects are written in one transaction, so a restart resumes exactly where it was.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from obi.core.incidents.engine import CLOSED, HOUR, LIVE, Effect, Engine, Incident, Member, Sensor
from obi.core.incidents.render import HOUR_US, RECUR_DAYS, Recurrence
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

_MIGRATIONS = (
    # v2 (feature 148): messages. A batch is one attempt to send; it exists only until its outcome
    # is known.
    """
    ALTER TABLE effects ADD COLUMN batch TEXT;
    CREATE TABLE batches (
        key TEXT PRIMARY KEY, text TEXT NOT NULL, names TEXT NOT NULL, own INTEGER NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE threads (
        name TEXT PRIMARY KEY, ts TEXT NOT NULL, text TEXT NOT NULL, own INTEGER NOT NULL,
        sent_us INTEGER NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE sent (id INTEGER PRIMARY KEY, at_us INTEGER NOT NULL);
    CREATE INDEX idx_sent_at ON sent (at_us);
    CREATE TABLE past (
        origin_kind TEXT NOT NULL, origin TEXT NOT NULL, first_us INTEGER NOT NULL,
        recovered_us INTEGER NOT NULL, PRIMARY KEY (origin_kind, origin, first_us)
    ) WITHOUT ROWID;
    CREATE INDEX idx_effects_due ON effects (state) WHERE state IN ('pending', 'sending');
    """,
    # v3 (feature 156): other alerts not sent because the incident had told it.
    """
    CREATE TABLE withheld (
        id INTEGER PRIMARY KEY, incident TEXT NOT NULL, at_us INTEGER NOT NULL,
        source TEXT NOT NULL, text TEXT NOT NULL
    );
    CREATE INDEX idx_withheld_incident ON withheld (incident, at_us);
    """,
    # v4 (feature 164): how far each reader of the inbox has read. What is over by now counts as
    # read. The service and the web server may both get here first, so it can run twice.
    """
    CREATE TABLE IF NOT EXISTS read_marks (
        reader TEXT NOT NULL, incident TEXT NOT NULL, effect INTEGER NOT NULL,
        at_us INTEGER NOT NULL, PRIMARY KEY (reader, incident)
    ) WITHOUT ROWID;
    INSERT OR IGNORE INTO read_marks
        SELECT 'shared', e.incident, MAX(e.id), MAX(e.at_us) FROM effects e
        JOIN incidents i ON i.id = e.incident WHERE i.state = 'closed' GROUP BY e.incident;
    """,
    # v5 (feature 166): devices that asked for push notifications, and how far each was told.
    """
    CREATE TABLE IF NOT EXISTS push_devices (
        id TEXT PRIMARY KEY, reader TEXT NOT NULL, label TEXT NOT NULL, endpoint TEXT NOT NULL,
        p256dh TEXT NOT NULL, auth TEXT NOT NULL, added_us INTEGER NOT NULL,
        cursor INTEGER NOT NULL, hello INTEGER NOT NULL, told_us INTEGER, error TEXT
    ) WITHOUT ROWID;
    """,
)


@dataclass(frozen=True)
class Pending:
    id: int
    at_us: int
    kind: str
    reason: str


@dataclass(frozen=True)
class Thread:
    """The first message about ``name``. ``own`` is false when it is a shared summary."""

    name: str
    ts: str
    text: str
    own: bool


@dataclass(frozen=True)
class Device:
    """A browser that asked for push notifications. ``hello``: a greeting is due."""

    id: str
    reader: str
    label: str
    endpoint: str
    p256dh: str
    auth: str
    added_us: int
    cursor: int
    hello: bool
    told_us: int | None
    error: str | None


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
    raw["left"] = tuple(raw.get("left", ()))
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
            apply_schema(self.conn, _SCHEMA, _MIGRATIONS)
        self._saved: dict[str, str] = {}

    @property
    def paused(self) -> bool:
        return self.get("paused") == "1"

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
            # Readings (145 phase 4) do not exist yet: nothing is due for them.
            [
                (at, e.incident, e.kind, e.reason, state if e.kind != "read" else "silent")
                for at, e in effects
            ],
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

    # --- messages (feature 148) ------------------------------------------------------------

    def pending(self) -> dict[str, list[Pending]]:
        """What is due, by incident, oldest first."""

        due: dict[str, list[Pending]] = {}
        for name, number, at, kind, reason in self.conn.execute(
            "SELECT incident, id, at_us, kind, reason FROM effects WHERE state = 'pending'"
            " ORDER BY id"
        ):
            due.setdefault(name, []).append(Pending(int(number), int(at), kind, reason))
        return due

    def waiting_since(self) -> int | None:
        row = self.conn.execute(
            "SELECT MIN(at_us) FROM effects WHERE state IN ('pending', 'sending')"
            " AND kind IN ('post', 'reply')"
        ).fetchone()
        return int(row[0]) if row[0] is not None else None

    def settle(self, ids: list[int], state: str) -> None:
        self.conn.executemany("UPDATE effects SET state = ? WHERE id = ?",
                              [(state, i) for i in ids])  # fmt: skip

    def withdraw(self, state: str) -> None:
        """Nothing that waits will be sent: messages were paused or switched off."""

        with self.transaction():
            self.conn.execute(
                "UPDATE effects SET state = ?, batch = NULL WHERE state IN ('pending', 'sending')",
                (state,),
            )
            self.conn.execute("DELETE FROM batches")

    def pause(self, paused: bool) -> None:
        self.put("paused", "1" if paused else "0")
        if paused:
            self.withdraw("paused")

    def begin(self, ids: list[int], key: str, text: str, names: list[str], *, own: bool) -> None:
        with self.transaction():
            self.conn.execute("INSERT OR REPLACE INTO batches VALUES (?, ?, ?, ?)",
                              (key, text, json.dumps(names), int(own)))  # fmt: skip
            self.conn.executemany(
                "UPDATE effects SET state = 'sending', batch = ? WHERE id = ?",
                [(key, i) for i in ids],
            )

    def batches(self) -> list[str]:
        return [str(row[0]) for row in self.conn.execute("SELECT key FROM batches")]

    def release(self, key: str) -> None:
        """It was not delivered: due again."""

        with self.transaction():
            self.conn.execute(
                "UPDATE effects SET state = 'pending', batch = NULL"
                " WHERE batch = ? AND state = 'sending'",
                (key,),
            )
            self.conn.execute("DELETE FROM batches WHERE key = ?", (key,))

    def finish(self, key: str, ts: str, now_us: int) -> tuple[list[str], str]:
        """It was delivered. The first message about an incident becomes its thread."""

        with self.transaction():
            text, raw, own = self.conn.execute(
                "SELECT text, names, own FROM batches WHERE key = ?", (key,)
            ).fetchone()
            names = [str(name) for name in json.loads(raw)]
            self.conn.execute(
                "UPDATE effects SET state = 'done' WHERE batch = ? AND state = 'sending'", (key,)
            )
            if key.startswith("open:"):
                self.conn.executemany(
                    "INSERT OR REPLACE INTO threads VALUES (?, ?, ?, ?, ?)",
                    [(name, ts, text, own, now_us) for name in names],
                )
            self.conn.execute("INSERT INTO sent (at_us) VALUES (?)", (now_us,))
            self.conn.execute("DELETE FROM batches WHERE key = ?", (key,))
        return names, str(text)

    def sent_since(self, at_us: int) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM sent WHERE at_us > ?", (at_us,)).fetchone()
        return int(row[0])

    def thread(self, name: str) -> Thread | None:
        row = self.conn.execute(
            "SELECT name, ts, text, own FROM threads WHERE name = ?", (name,)
        ).fetchone()
        return Thread(str(row[0]), str(row[1]), str(row[2]), bool(row[3])) if row else None

    def add_thread(self, name: str, ts: str, text: str, now_us: int) -> None:
        self.conn.execute("INSERT OR REPLACE INTO threads VALUES (?, ?, ?, 1, ?)",
                          (name, ts, text, now_us))  # fmt: skip

    def drop_thread(self, name: str) -> None:
        self.conn.execute("DELETE FROM threads WHERE name = ?", (name,))

    def edited(self, name: str, text: str) -> None:
        self.conn.execute("UPDATE threads SET text = ? WHERE name = ?", (text, name))

    def recurrence(self, incident: Incident) -> Recurrence:
        """When earlier outages of the same place in the last 30 days ended."""

        window = (incident.origin_kind, incident.origin,
                  incident.first_us - RECUR_DAYS * 24 * HOUR_US, incident.first_us)  # fmt: skip
        rows = self.conn.execute(
            "SELECT first_us, recovered_us FROM incidents WHERE origin_kind = ? AND origin = ?"
            " AND first_us >= ? AND first_us < ? AND recovered_us IS NOT NULL"
            " AND announced_us IS NOT NULL AND state NOT IN ('merged', 'blip')"
            " UNION SELECT first_us, recovered_us FROM past WHERE origin_kind = ? AND origin = ?"
            " AND first_us >= ? AND first_us < ? ORDER BY first_us",
            (*window, *window),
        )
        return Recurrence(tuple(int(end) for _, end in rows))

    def outages(self, since_us: int) -> list[tuple[str, str, int, int, str | None]]:
        """Finished outages: kind and name of the origin, start, end, logged cause (152)."""

        return [
            (str(kind), str(origin), int(first), int(end), cause)
            for kind, origin, first, end, cause in self.conn.execute(
                "SELECT origin_kind, origin, first_us, recovered_us, cause FROM incidents"
                " WHERE first_us >= ? AND recovered_us IS NOT NULL AND announced_us IS NOT NULL"
                " AND state NOT IN ('merged', 'blip')"
                " UNION SELECT origin_kind, origin, first_us, recovered_us, NULL FROM past"
                " WHERE first_us >= ? ORDER BY first_us",
                (since_us, since_us),
            )
        ]

    def remember_past(self, incidents: Iterable[Incident]) -> int:
        """Keep replayed outages from before recording began, for :meth:`recurrence`."""

        limit = self.first_us()
        rows = [
            (i.origin_kind, i.origin, i.first_us, i.recovered_us)
            for i in incidents
            if i.announced_us is not None
            and i.recovered_us is not None
            and i.merged_into is None
            and (limit is None or i.first_us < limit)
        ]
        with self.transaction():
            self.conn.executemany("INSERT OR REPLACE INTO past VALUES (?, ?, ?, ?)", rows)
        return len(rows)

    # --- folding (feature 156) -------------------------------------------------------------

    def recent(self, since_us: int) -> list[Incident]:
        """Open incidents, and those closed since then; oldest first."""

        marks = ", ".join("?" * len(LIVE))
        rows = self.conn.execute(
            f"SELECT body FROM incidents WHERE state IN ({marks})"
            " OR (state = 'closed' AND changed_us > ?) ORDER BY first_us",
            (*LIVE, since_us - 24 * HOUR),
        )
        found = [load_incident(body) for (body,) in rows]
        return [i for i in found if i.closed_us is None or i.closed_us > since_us]

    def told(self) -> set[str]:
        """Everything the operator has a message about."""

        return {str(row[0]) for row in self.conn.execute("SELECT name FROM threads")}

    def late(self) -> set[str]:
        """Incidents with news that has not been delivered."""

        return {
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT incident FROM effects WHERE state IN ('pending', 'sending')"
                " AND kind IN ('post', 'reply')"
            )
        }

    def withhold(self, name: str, at_us: int, source: str, texts: list[str]) -> None:
        with self.transaction():
            self.conn.executemany(
                "INSERT INTO withheld (incident, at_us, source, text) VALUES (?, ?, ?, ?)",
                [(name, at_us, source, text) for text in texts],
            )

    def withheld(self, name: str) -> list[tuple[int, str, str]]:
        return [
            (int(at), str(source), str(text))
            for at, source, text in self.conn.execute(
                "SELECT at_us, source, text FROM withheld WHERE incident = ? ORDER BY id", (name,)
            )
        ]

    # --- the inbox (feature 164) -----------------------------------------------------------

    def news(self, name: str, kinds: tuple[str, ...]) -> list[tuple[int, int, str, str]]:
        """Everything worth telling about an incident, sent or not: id, time, kind, reason."""

        marks = ", ".join("?" * len(kinds))
        return [
            (int(number), int(at), str(kind), str(reason))
            for number, at, kind, reason in self.conn.execute(
                "SELECT id, at_us, kind, reason FROM effects WHERE incident = ?"
                f" AND kind IN ({marks}) ORDER BY id",
                (name, *kinds),
            )
        ]

    def marks(self, reader: str) -> dict[str, int]:
        return {
            str(name): int(effect)
            for name, effect in self.conn.execute(
                "SELECT incident, effect FROM read_marks WHERE reader = ?", (reader,)
            )
        }

    def mark_read(
        self, reader: str, upto: Mapping[str, int], now_us: int, *, seen: bool = True
    ) -> None:
        """A mark only moves forward, and never past news that exists."""

        with self.transaction():
            if not seen:
                self.conn.executemany(
                    "DELETE FROM read_marks WHERE reader = ? AND incident = ?",
                    [(reader, name) for name in upto],
                )
                return
            self.conn.executemany(
                "INSERT INTO read_marks SELECT ?, incident, MAX(id), ? FROM effects"
                " WHERE incident = ? AND id <= ? GROUP BY incident"
                " ON CONFLICT (reader, incident) DO UPDATE SET"
                " effect = MAX(effect, excluded.effect), at_us = excluded.at_us",
                [(reader, now_us, name, number) for name, number in upto.items()],
            )

    # --- push notifications (feature 166) --------------------------------------------------

    def newest_effect(self) -> int:
        return int(self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM effects").fetchone()[0])

    def news_after(self, cursor: int, kinds: tuple[str, ...]) -> list[tuple[str, int, str, str]]:
        """Incident, time, kind and reason of everything worth telling since ``cursor``."""

        marks = ", ".join("?" * len(kinds))
        return [
            (str(name), int(at), str(kind), str(reason))
            for name, at, kind, reason in self.conn.execute(
                "SELECT incident, at_us, kind, reason FROM effects WHERE id > ?"
                f" AND kind IN ({marks}) ORDER BY id",
                (cursor, *kinds),
            )
        ]

    def devices(self) -> list[Device]:
        rows = self.conn.execute(
            "SELECT id, reader, label, endpoint, p256dh, auth, added_us, cursor, hello, told_us,"
            " error FROM push_devices ORDER BY added_us, id"
        ).fetchall()
        return [Device(*row) for row in rows]

    def add_device(
        self, name: str, reader: str, label: str, keys: tuple[str, str, str], now_us: int
    ) -> None:
        """Told from now on. Signing up again renews the keys and greets again."""

        self.conn.execute(
            "INSERT OR REPLACE INTO push_devices VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL)",
            (name, reader, label, *keys, now_us, self.newest_effect()),
        )

    def remove_device(self, name: str) -> bool:
        gone = self.conn.execute("DELETE FROM push_devices WHERE id = ?", (name,))
        return gone.rowcount > 0

    def greet_devices(self) -> None:
        self.conn.execute("UPDATE push_devices SET hello = 1")

    def device_told(self, name: str, cursor: int, now_us: int | None) -> None:
        """``now_us`` is ``None`` when there was nothing to say to it."""

        self.conn.execute(
            "UPDATE push_devices SET cursor = ?, hello = 0, error = NULL,"
            " told_us = COALESCE(?, told_us) WHERE id = ?",
            (cursor, now_us, name),
        )

    def device_failed(self, name: str, error: str) -> None:
        self.conn.execute("UPDATE push_devices SET error = ? WHERE id = ?", (error, name))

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
