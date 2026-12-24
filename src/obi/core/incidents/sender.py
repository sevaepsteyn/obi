"""Turns pending effects into messages (feature 148): each incident told once, nothing lost.

What is due is in the store before Slack is called. An attempt whose outcome is unknown (a timeout,
a crash) is looked up by its key before anything is sent again. Text is written from the incident's
present state, so news that had to wait arrives as one message rather than a queue of old ones.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import tzinfo
from typing import Protocol

from obi.core.incidents import render
from obi.core.incidents.engine import MERGED, Incident
from obi.core.incidents.store import IncidentStore, Pending, Thread

logger = logging.getLogger("obi")

SECOND, MINUTE, HOUR = 1_000_000, 60_000_000, 3_600_000_000
RETRY_FIRST_US, RETRY_MAX_US = 5 * SECOND, 5 * MINUTE
MAX_PER_HOUR = 30
#: More finished, never-told incidents than this arrive as one summary.
SUMMARY_OVER = 3
NOTIFY = ("post", "reply")


class Refused(Exception):
    """The message was certainly not delivered. ``gone``: the thread itself no longer exists."""

    def __init__(self, reason: str, *, gone: bool = False) -> None:
        super().__init__(reason)
        self.gone = gone


class Unknown(Exception):
    """No answer: the message may or may not have been delivered."""


class Messenger(Protocol):
    """A direct conversation with the operator. Methods raise only the two exceptions above."""

    def post(self, text: str, key: str, thread: str | None = None) -> str: ...
    def edit(self, ts: str, text: str) -> None: ...
    def find(self, key: str, thread: str | None = None) -> str | None: ...


class Sender:
    def __init__(
        self,
        store: IncidentStore,
        messenger: Messenger,
        *,
        tz: tzinfo,
        audit: Callable[[str, str, str, str | None], None] = lambda *_: None,
    ) -> None:
        self._store, self._to, self._tz, self._audit = store, messenger, tz, audit
        self._wait_us, self._next_us = 0, 0

    def turn(self, now_us: int) -> None:
        """Send what is due. A failure ends the turn and sets when to try again."""

        if now_us < self._next_us:
            return
        try:
            self._turn(now_us)
        except (Refused, Unknown) as exc:
            self._wait_us = min(max(self._wait_us * 2, RETRY_FIRST_US), RETRY_MAX_US)
            self._next_us = now_us + self._wait_us
            logger.warning("incident message not sent", extra={"error": str(exc)})
        else:
            self._wait_us = 0

    def _turn(self, now_us: int) -> None:
        for batch in self._store.batches():
            self._resolve(batch, now_us)
        waiting = self._store.pending()
        if not waiting:
            return
        fresh: list[tuple[Incident, list[Pending]]] = []
        known: list[tuple[Incident, list[Pending]]] = []
        for name, effects in waiting.items():
            incident = self._store.incident(name)
            if incident is None:
                self._store.settle([e.id for e in effects], "dropped")
                continue
            (known if self._store.thread(name) else fresh).append((incident, effects))
        for incident, effects in known:
            self._follow_up(incident, effects, now_us)
        self._introduce(fresh, now_us)

    # --- an incident nobody has been told of -----------------------------------------------------

    def _introduce(self, fresh: list[tuple[Incident, list[Pending]]], now_us: int) -> None:
        tell, over = [], []
        for incident, effects in fresh:
            # Merged: the other incident tells it. Edits alone are not news.
            if incident.state == MERGED or not any(e.kind in NOTIFY for e in effects):
                self._store.settle([e.id for e in effects], "dropped")
            elif incident.recovered_us is not None and not incident.down:
                over.append((incident, effects))
            else:
                tell.append((incident, effects))
        if len(over) > SUMMARY_OVER:
            if self._room(now_us):
                names = [i.id for i, _ in over]
                ids = [e.id for _, effects in over for e in effects]
                text = render.summary([i for i, _ in over], self._tz)
                self._post(names, ids, text, own=False, now_us=now_us)
        else:
            tell = sorted(tell + over, key=lambda pair: pair[0].first_us)
        for incident, effects in tell:
            if not self._room(now_us):
                return
            text = self._opening(incident)
            self._post([incident.id], [e.id for e in effects], text, own=True, now_us=now_us)

    def _post(self, names: list[str], ids: list[int], text: str, *, own: bool, now_us: int) -> None:
        key = f"open:{names[0]}:{ids[-1]}"
        self._store.begin(ids, key, text, names, own=own)
        ts = self._call(key, lambda: self._to.post(text, key))
        self._delivered(key, ts, now_us)

    # --- an incident with a thread ---------------------------------------------------------------

    def _follow_up(self, incident: Incident, effects: list[Pending], now_us: int) -> None:
        thread = self._store.thread(incident.id)
        assert thread is not None
        news = [e for e in effects if e.kind in NOTIFY]
        if news and not self._room(now_us):
            return
        if news:
            # A reminder that something is still down is only worth sending while it is the latest.
            told = [e for e in news if e.reason != "open" or e is news[-1]]
            lines = [render.reply(incident, e.reason, e.at_us, self._tz) for e in told]
            text = "\n".join(dict.fromkeys(lines))
            key = f"reply:{incident.id}:{news[-1].id}"
            self._store.begin([e.id for e in news], key, text, [incident.id], own=True)
            try:
                ts = self._call(key, lambda: self._to.post(text, key, thread.ts))
            except Refused as exc:
                if exc.gone:  # the operator deleted it: the next turn starts a new one
                    self._store.drop_thread(incident.id)
                raise
            self._delivered(key, ts, now_us)
        if thread.own:
            self.edit(thread, self._opening(incident))
        self._store.settle([e.id for e in effects if e.kind not in NOTIFY], "done")

    def edit(self, thread: Thread, text: str) -> None:
        if text == thread.text:
            return
        try:
            self._to.edit(thread.ts, text)
        except Refused as exc:
            if not exc.gone:
                raise
            return  # deleted: nothing left to keep current
        self._store.edited(thread.name, text)
        self._audit("incident_edit", thread.name, text, None)

    def _opening(self, incident: Incident) -> str:
        return render.opening(incident, self._store.recurrence(incident), self._tz)

    # --- one attempt -----------------------------------------------------------------------------

    def _call(self, key: str, send: Callable[[], str]) -> str:
        try:
            return send()
        except Refused as exc:
            self._store.release(key)
            self._audit("incident_message", key, "", str(exc))
            raise

    def _resolve(self, key: str, now_us: int) -> None:
        """The outcome of an earlier attempt is not known. Ask before repeating it."""

        thread = None
        if key.startswith("reply:"):
            known = self._store.thread(key.split(":")[1])
            thread = known.ts if known else None
        ts = self._to.find(key, thread)
        if ts is None:
            self._store.release(key)
        else:
            self._delivered(key, ts, now_us)

    def _delivered(self, key: str, ts: str, now_us: int) -> None:
        names, text = self._store.finish(key, ts, now_us)
        self._audit("incident_message", ", ".join(names), text, None)

    def _room(self, now_us: int) -> bool:
        return self._store.sent_since(now_us - HOUR) < MAX_PER_HOUR

    # --- loss of sight ---------------------------------------------------------------------------

    def notice(self, from_us: int, text: str, now_us: int) -> None:
        """One message for one period without sight, then edits to it."""

        name = f"blind:{from_us}"
        if now_us < self._next_us:
            return
        try:
            thread = self._store.thread(name)
            if thread is not None:
                self.edit(thread, text)
                return
            key = f"open:{name}"
            ts = self._to.find(key)  # there is no record of an attempt, so always look first
            if ts is None:
                ts = self._to.post(text, key)
            self._store.add_thread(name, ts, text, now_us)
            self._audit("incident_message", name, text, None)
        except (Refused, Unknown) as exc:
            self._next_us = now_us + RETRY_FIRST_US * 6
            logger.warning("sight notice not sent", extra={"error": str(exc)})
