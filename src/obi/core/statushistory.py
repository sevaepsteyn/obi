"""Every state change of every dashboard item, kept for good (feature 144).

``board.json`` is overwritten each minute, so an outage leaves no trace on it once it ends. The
dash cycle hands each finished board to :func:`record_board`, which appends only the differences.
Periods in which the dashboard did not run are stored as gaps: "no changes recorded" and "nobody
was looking" must never read the same.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING

from obi.core.storebase import StoreError, apply_schema

if TYPE_CHECKING:
    from obi.core.dash import Board

__all__ = ["StoreError", "connect", "connect_readonly", "record_board", "search"]

HISTORY_FILE = "history.db"
#: The dash runs every minute and may take most of one; three missed turns is a real gap.
GAP_US = 180 * 1_000_000
#: An item its tile no longer evaluates (renamed, decommissioned). Not a recovery.
ABSENT = "absent"
MAX_LIMIT = 500

# Frozen v1 (see storebase.apply_schema): later changes are migrations, never edits.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS changes (
    id          INTEGER PRIMARY KEY,
    at_us       INTEGER NOT NULL,
    signal      TEXT    NOT NULL,
    item        TEXT    NOT NULL,
    label       TEXT    NOT NULL,
    old         TEXT,
    new         TEXT    NOT NULL,
    detail      TEXT    NOT NULL,
    maintenance TEXT,
    held_us     INTEGER            -- time spent in ``old``; NULL when unknown
);
CREATE INDEX IF NOT EXISTS idx_changes_at ON changes (at_us);
CREATE INDEX IF NOT EXISTS idx_changes_item ON changes (signal, item, at_us);
CREATE TABLE IF NOT EXISTS latest (
    signal      TEXT    NOT NULL,
    item        TEXT    NOT NULL,
    label       TEXT    NOT NULL,
    state       TEXT    NOT NULL,
    since_us    INTEGER NOT NULL,
    detail      TEXT    NOT NULL,
    maintenance TEXT,
    PRIMARY KEY (signal, item)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gaps (
    from_us INTEGER PRIMARY KEY,
    to_us   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cycle (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    first_us INTEGER NOT NULL,
    last_us  INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class StatusChange:
    """One item moving between states. ``held_s`` is how long it had been in ``old``."""

    at_us: int
    signal: str
    item: str
    label: str
    old: str | None
    new: str
    detail: str
    maintenance: str | None = None
    held_s: float | None = None


@dataclass(frozen=True)
class OpeningState:
    """An item that was already unhealthy when the window opened."""

    signal: str
    label: str
    state: str
    since_us: int | None
    maintenance: str | None = None


@dataclass
class History:
    """One search's answer; ``changes`` are oldest first."""

    changes: list[StatusChange] = field(default_factory=list)
    omitted: int = 0
    opening: list[OpeningState] = field(default_factory=list)
    gaps: list[tuple[int, int]] = field(default_factory=list)
    first_us: int | None = None
    last_us: int | None = None


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=2.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    apply_schema(conn, _SCHEMA)
    return conn


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True, timeout=2.0)


def last_recorded_us(db_path: Path) -> int | None:
    """When a cycle was last recorded; ``None`` for a store that does not exist yet."""

    if not db_path.exists():
        return None
    conn = connect_readonly(db_path)
    try:
        row = conn.execute("SELECT last_us FROM cycle").fetchone()
    finally:
        conn.close()
    return int(row[0]) if row is not None else None


def record_board(conn: sqlite3.Connection, board: Board) -> int:
    """Append what changed since the last recorded board; returns the number of changes.

    One transaction. The first board ever seen is the starting point, not a set of changes. A
    board no newer than the last one is ignored, so a repeated cycle records nothing twice.
    """

    now_us = board.generated_at_us
    row = conn.execute("SELECT last_us FROM cycle").fetchone()
    last_us = int(row[0]) if row is not None else None
    if last_us is not None and now_us <= last_us:
        return 0
    known = {
        (signal, item): (label, state, maintenance, since_us)
        for signal, item, label, state, maintenance, since_us in conn.execute(
            "SELECT signal, item, label, state, maintenance, since_us FROM latest"
        )
    }
    changes: list[tuple[object, ...]] = []
    latest: list[tuple[object, ...]] = []
    seen: set[tuple[str, str]] = set()
    evaluated: set[str] = set()
    for tile in board.tiles:
        if tile.items:
            evaluated.add(tile.signal)
        for item in tile.items:
            key = (tile.signal, item.key)
            if key in seen:
                continue
            seen.add(key)
            before = known.get(key)
            if before is not None and before[1] == item.state:
                continue
            at_us = now_us
            # The item's own clock is the better one, unless it predates what was recorded.
            floor_us = last_us if last_us is not None and before is not None else 0
            if item.since_us is not None and floor_us < item.since_us <= now_us:
                at_us = item.since_us
            latest.append(
                (*key, item.label, item.state, at_us, item.detail, item.maintenance)
            )
            if last_us is None or (before is None and item.state == "green"):
                continue  # the starting point, or a healthy newcomer: nothing happened
            old = before[1] if before is not None else None
            held = at_us - before[3] if before is not None else None
            changes.append(
                (at_us, *key, item.label, old, item.state, item.detail, item.maintenance, held)
            )
    for key, (label, state, maintenance, since_us) in known.items():
        if key in seen or state == ABSENT or key[0] not in evaluated:
            continue
        # A router that cannot be polled stands in for its own monitors ("gw" for "gw|target"),
        # and they replace it when it answers. The first says nothing about the monitors; the
        # second is the router becoming readable again.
        if (key[0], key[1].split("|", 1)[0]) in seen:
            continue
        readable = any(sig == key[0] and name.startswith(f"{key[1]}|") for sig, name in seen)
        new = "green" if readable else ABSENT
        if new == state:
            continue  # already recorded as readable: nothing has changed since
        detail = "readable again" if readable else "no longer on the dashboard"
        latest.append((*key, label, new, now_us, detail, maintenance))
        held = now_us - since_us
        changes.append((now_us, *key, label, state, new, detail, maintenance, held))
    with conn:
        conn.executemany(
            "INSERT INTO changes (at_us, signal, item, label, old, new, detail, maintenance, "
            "held_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            changes,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO latest (signal, item, label, state, since_us, detail, "
            "maintenance) VALUES (?, ?, ?, ?, ?, ?, ?)",
            latest,
        )
        if last_us is not None and now_us - last_us > GAP_US:
            conn.execute("INSERT INTO gaps (from_us, to_us) VALUES (?, ?)", (last_us, now_us))
        conn.execute(
            "INSERT INTO cycle (id, first_us, last_us) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET last_us = excluded.last_us",
            (now_us, now_us),
        )
    return len(changes)


def _like(text: str) -> str:
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search(
    conn: sqlite3.Connection,
    *,
    since_us: int,
    until_us: int,
    item: str | None = None,
    signal: str | None = None,
    limit: int = 100,
) -> History:
    """Changes in ``[since_us, until_us)``, plus what was already wrong when the window opened.

    Over ``limit``, the newest are kept and ``omitted`` counts the rest.
    """

    limit = max(1, min(limit, MAX_LIMIT))
    clause, params = "", []
    if item:
        clause += " AND (LOWER(label) LIKE ? ESCAPE '\\' OR LOWER(item) LIKE ? ESCAPE '\\')"
        params += [_like(item), _like(item)]
    if signal:
        clause += " AND signal = ?"
        params.append(signal.lower())
    window = f"FROM changes WHERE at_us >= ? AND at_us < ?{clause}"
    count = conn.execute(f"SELECT COUNT(*) {window}", (since_us, until_us, *params))
    total = int(count.fetchone()[0])
    rows = conn.execute(
        "SELECT at_us, signal, item, label, old, new, detail, maintenance, held_us / 1e6 "
        f"{window} ORDER BY at_us DESC, id DESC LIMIT ?",
        (since_us, until_us, *params, limit),
    ).fetchall()
    result = History(
        changes=[StatusChange(*row) for row in reversed(rows)],
        omitted=max(0, total - len(rows)),
    )
    for sig, key, label, state, state_since, maintenance in conn.execute(
        f"SELECT signal, item, label, state, since_us, maintenance FROM latest WHERE 1 = 1{clause} "
        "ORDER BY signal, label",
        params,
    ).fetchall():
        prior = conn.execute(
            "SELECT new, at_us, maintenance FROM changes WHERE signal = ? AND item = ? "
            "AND at_us < ? ORDER BY at_us DESC, id DESC LIMIT 1",
            (sig, key, since_us),
        ).fetchone()
        opening: tuple[str | None, int | None, str | None]
        if prior is not None:
            opening = (prior[0], prior[1], prior[2])
        else:
            later = conn.execute(
                "SELECT old, maintenance FROM changes WHERE signal = ? AND item = ? "
                "ORDER BY at_us, id LIMIT 1",
                (sig, key),
            ).fetchone()
            if later is not None:
                opening = (later[0], None, later[1])
            else:
                opening = (state if state_since < since_us else None, state_since, maintenance)
        if opening[0] not in (None, "green", ABSENT):
            result.opening.append(OpeningState(sig, label, str(opening[0]), *opening[1:]))
    result.gaps = [
        (int(a), int(b))
        for a, b in conn.execute(
            "SELECT from_us, to_us FROM gaps WHERE to_us > ? AND from_us < ? ORDER BY from_us",
            (since_us, until_us),
        )
    ]
    row = conn.execute("SELECT first_us, last_us FROM cycle").fetchone()
    if row is not None:
        result.first_us, result.last_us = int(row[0]), int(row[1])
    return result


def _clock(us: int, tz: tzinfo) -> str:
    return datetime.fromtimestamp(us / 1e6, tz=tz).strftime("%Y-%m-%d %H:%M:%S")


def render(history: History, *, since_us: int, until_us: int, tz: tzinfo = UTC) -> str:
    """The plain-text answer shared by the tool and the CLI."""

    from obi.core.dash import _fmt_duration

    if history.first_us is None or history.last_us is None:
        return "No status history has been recorded yet; the dashboard cycle writes it."
    lines = [f"Status changes {_clock(since_us, tz)} to {_clock(until_us, tz)} ({tz}):"]
    if since_us < history.first_us:
        lines.append(
            f"NOTE: recording began {_clock(history.first_us, tz)}; nothing is known here before "
            "that (use logs, outage records and metrics)."
        )
    for start, end in history.gaps:
        lines.append(
            f"NOTE: the dashboard was not running {_clock(start, tz)} to {_clock(end, tz)}; "
            "changes in that period are unknown."
        )
    if until_us > history.last_us + GAP_US:
        lines.append(f"NOTE: nothing has been recorded since {_clock(history.last_us, tz)}.")
    for entry in history.opening[:40]:
        since = f" since {_clock(entry.since_us, tz)}" if entry.since_us is not None else ""
        muted = " (maintenance)" if entry.maintenance is not None else ""
        lines.append(f"- already {entry.state}{since}: [{entry.signal}] {entry.label}{muted}")
    if len(history.opening) > 40:
        lines.append(f"…and {len(history.opening) - 40} more already unhealthy at the start.")
    if history.omitted:
        lines.append(f"…{history.omitted} earlier change(s) not shown; narrow the item or window.")
    for change in history.changes:
        held = f" after {_fmt_duration(change.held_s)}" if change.held_s is not None else ""
        muted = " (maintenance)" if change.maintenance is not None else ""
        detail = f" — {change.detail}" if change.detail else ""
        lines.append(
            f"{_clock(change.at_us, tz)} [{change.signal}] {change.label}{muted}: "
            f"{change.old or 'new'} → {change.new}{held}{detail}"
        )
    if not history.changes:
        lines.append("No changes recorded in this window.")
    return "\n".join(lines)
