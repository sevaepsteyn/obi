"""The incident inbox (feature 164): what happened, and what a reader has not seen yet.

The service already stores every piece of news about an incident, whatever its stage, so the inbox
needs no delivery of its own: "new" is the news after a reader's mark. A mark belongs to one reader.
There is one shared reader today; accounts, email and push get readers of their own.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

from obi.core.incidents import render
from obi.core.incidents.engine import Incident
from obi.core.incidents.sender import NOTIFY
from obi.core.incidents.store import IncidentStore

#: The reader everyone is until obi has accounts.
SHARED = "shared"
WINDOW_US = 30 * 24 * render.HOUR_US
LIMIT = 200
#: The service reports every 30 s. Older than this, silence does not mean that all is well.
STALE_US = 180_000_000
#: "Still down" is no news to someone who has seen the incident.
REMINDERS = ("open", "still flapping")

_ICONS = re.compile(r":(?:red_circle|large_orange_circle|white_check_mark|eye): ")


@dataclass(frozen=True)
class News:
    id: int
    at_us: int
    text: str
    new: bool


@dataclass(frozen=True)
class Entry:
    id: str
    down: bool
    severity: str
    headline: str
    began_us: int
    ended_us: int | None
    details: tuple[str, ...]
    affected: tuple[str, ...]
    news: tuple[News, ...]

    @property
    def new(self) -> bool:
        return any(n.new for n in self.news)

    @property
    def last(self) -> int:
        """Marking up to here means: seen as shown. Later news stays new."""

        return self.news[-1].id


@dataclass(frozen=True)
class Inbox:
    """Incidents still down first, then newest first. ``warning``: why this may be incomplete."""

    entries: tuple[Entry, ...] = ()
    warning: str | None = None

    @property
    def new(self) -> int:
        return sum(e.new for e in self.entries)

    @property
    def newest(self) -> int:
        """The latest news, seen or not: what a surface has shown so far."""

        return max((n.id for e in self.entries for n in e.news), default=0)

    def arrived(self, since: int) -> bool:
        """Is there unseen news later than ``since``, an earlier :attr:`newest`?"""

        return any(n.new and n.id > since for e in self.entries for n in e.news)


def _plain(text: str) -> str:
    """Slack text without its markup. Device text cannot contain ``*``: render removed it."""

    return html.unescape(_ICONS.sub("", text).replace("*", ""))


def _news(incident: Incident, rows: list[tuple[int, int, str, str]], seen: int,
          tz: tzinfo) -> tuple[News, ...]:  # fmt: skip
    ends = [number for number, _, _, reason in rows if reason == "recovered"]
    found = []
    for number, at, kind, reason in rows:
        if kind == "post":
            text = "Reported"
        elif number in ends[:-1]:  # it failed again since: this return had its own duration
            text = render.reply(replace(incident, recovered_us=None, left=()), reason, at, tz)
        else:
            text = render.reply(incident, reason, at, tz)
        new = number > seen and reason not in REMINDERS
        found.append(News(number, at, _plain(text), new))
    return tuple(found)


def _entry(store: IncidentStore, incident: Incident, seen: int, tz: tzinfo) -> Entry | None:
    rows = store.news(incident.id, NOTIFY)
    if not rows:
        return None  # too short to report, or not reported yet
    lines = _plain(render.opening(incident, store.recurrence(incident), tz)).split("\n")
    down = incident.recovered_us is None or bool(incident.down)
    return Entry(
        id=incident.id,
        down=down,
        severity=incident.severity,
        headline=lines[0],
        began_us=incident.began_us,
        ended_us=None if down else incident.recovered_us,
        details=tuple(lines[1:-1]),  # the last line is the id
        affected=tuple(
            f"{m.item.replace('~', ' - ')} ({'down' if m.down else 'back'})"
            for m in sorted(incident.members.values(), key=lambda m: m.down_us)
        ),
        news=_news(incident, rows, seen, tz),
    )


def _warning(store: IncidentStore, now_us: int, tz: tzinfo) -> str | None:
    reported = json.loads(store.get("status") or "{}").get("at_us") or store.get("clock_us")
    if reported is None:
        return "The incident service has not recorded anything yet: obi incidents start"
    if now_us - int(reported) > STALE_US:
        return (
            f"The incident service has not reported since {render.when(int(reported), tz)}; "
            "newer failures are missing here: obi incidents status"
        )
    blind = store.blind_periods(now_us - 1, now_us)
    if blind and blind[-1][1] is None:
        start, _, reason = blind[-1]
        return _plain(render.blind_notice(start, None, reason, tz)).replace("\n", " ")
    return None


def read(store: IncidentStore, now_us: int, tz: tzinfo, reader: str = SHARED) -> Inbox:
    marks = store.marks(reader)
    found = store.find(since_us=now_us - WINDOW_US, until_us=now_us + 1, limit=LIMIT)
    entries = [e for i in found if (e := _entry(store, i, marks.get(i.id, 0), tz))]
    entries.sort(key=lambda e: (not e.down, -e.began_us))
    return Inbox(tuple(entries), _warning(store, now_us, tz))


class Desk:
    """The inbox of one config: opens the store per call, so nothing is held between reads."""

    def __init__(self, path: Path, tz: tzinfo = UTC, reader: str = SHARED) -> None:
        self.path, self.tz, self.reader = path, tz, reader

    def _with(self, use: Callable[[IncidentStore], Any], *, write: bool = False) -> Any:
        store = IncidentStore(self.path, readonly=not write)
        try:
            return use(store)
        finally:
            store.close()

    def read(self, now_us: int) -> Inbox | None:
        """``None``: nothing was ever recorded."""

        if not self.path.exists():
            return None

        def use(store: IncidentStore) -> Inbox:
            return read(store, now_us, self.tz, self.reader)

        try:
            inbox: Inbox = self._with(use)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            inbox = self._with(use, write=True)  # written by an older obi: opening upgrades it
        return inbox

    def mark(self, upto: Mapping[str, int], now_us: int, *, seen: bool = True) -> None:
        """Seen up to the given news of each incident, or (``seen=False``) new again."""

        if upto and self.path.exists():
            self._with(lambda s: s.mark_read(self.reader, upto, now_us, seen=seen), write=True)


def to_dict(inbox: Inbox, tz: tzinfo) -> dict[str, Any]:
    def iso(us: int | None) -> str | None:
        return datetime.fromtimestamp(us / 1e6, tz).isoformat() if us is not None else None

    incidents = []
    for e in inbox.entries:
        raw = asdict(e)
        raw["began"], raw["ended"] = iso(raw.pop("began_us")), iso(raw.pop("ended_us"))
        raw["news"] = [
            {"id": n.id, "at": iso(n.at_us), "text": n.text, "new": n.new} for n in e.news
        ]
        incidents.append({**raw, "new": e.new, "last": e.last})
    return {
        "warning": inbox.warning, "new": inbox.new, "newest": inbox.newest, "incidents": incidents
    }  # fmt: skip
