"""What the operator has already been told, so it is not told twice (feature 156).

:class:`Cover` answers, for one device or link, whether an open incident the operator has received
speaks for it. :class:`Fold` stands between the dashboard pager and Slack and acts on the answer.
Only a working incident service can withhold anything: every doubt and every error means "send".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import tzinfo
from pathlib import Path
from typing import Any

from obi.core.config import Config
from obi.core.dash import (
    HELD,
    PAGER_STATE_FILE,
    DeliverFn,
    PagerEvent,
    PagerMember,
    load_json,
    write_json_atomic,
)
from obi.core.incidents.engine import GATHERING, HOUR, MINUTE, SECOND, Incident
from obi.core.incidents.history import describe
from obi.core.incidents.map import Place, SiteMap
from obi.core.incidents.store import IncidentStore

logger = logging.getLogger("obi")

SEND, HOLD, WITHHOLD = "send", "hold", "withhold"
#: The service beats every 15 s. Older than this, it does not vouch for anything.
ALIVE_US = 60 * SECOND
#: How long an alert waits for an incident that has not been heard of, or not been delivered.
HOLD_US = 2 * MINUTE
#: How long when the service has it in hand: it announces a spare link only after 5 minutes.
IN_HAND_US = 8 * MINUTE
RECENT_US = 2 * HOUR
FOLD_STATE_FILE = "fold-state.json"
#: The dashboard tiles an incident can speak for.
FOLDED_SIGNALS = ("fleet", "netwatch")


@dataclass(frozen=True)
class Verdict:
    action: str
    incident: str = ""


@dataclass
class Cover:
    """The incidents as the operator knows them, read once. Not ``working``: send everything."""

    working: bool = False
    sites: SiteMap = field(default_factory=lambda: SiteMap.build([], home=""))
    incidents: list[Incident] = field(default_factory=list)
    told: set[str] = field(default_factory=set)
    late: set[str] = field(default_factory=set)  # has news that is not delivered yet
    blind: str | None = None  # the name of the present period without sight
    db_path: Path | None = None

    @classmethod
    def load(cls, config: Config, now_us: int) -> Cover:
        try:
            return cls._load(config, now_us)
        except Exception as exc:  # noqa: BLE001 — not knowing means sending
            logger.warning("incidents unreadable, nothing withheld", extra={"error": repr(exc)})
            return cls()

    @classmethod
    def _load(cls, config: Config, now_us: int) -> Cover:
        from obi.core import service
        from obi.core.incidents.service import home_site, incidents_db

        settings = config.incidents
        if settings is None or settings.stage != "fold":
            return cls()
        beat = service.read_heartbeat(service.incidents_spec().heartbeat_path)
        if beat is None or not beat.connected or now_us - beat.ts * 1e6 > ALIVE_US:
            return cls()
        path = incidents_db(config)
        store = IncidentStore(path, readonly=True)
        try:
            if store.paused:
                return cls()
            incidents = store.recent(now_us - RECENT_US)
            told, late = store.told(), store.late()
            names = json.loads(store.get("names") or "[]")
            periods = store.blind_periods(now_us - 1, now_us)
        finally:
            store.close()
        extra = config.dash.pager.extra_sites if config.dash is not None else ()
        sites = SiteMap.build(
            names, home=home_site(config), extra_sites=extra, extra_links=settings.extra_links,
            homes=settings.homes,
        )
        blind = next((f"blind:{start}" for start, end, _ in periods if end is None), None)
        return cls(True, sites, incidents, told, late, blind, path)

    # --- one alert ---------------------------------------------------------------------------

    def place(self, label: str) -> Place | None:
        return self.sites.locate(label)

    def verdict(self, label: str, age_us: int) -> Verdict:
        """``age_us`` is how long this alert has been waiting, not how long the item is down."""

        if not self.working:
            return Verdict(SEND)
        if self.blind is not None:
            if self.blind in self.told:
                return Verdict(WITHHOLD, self.blind)
            return Verdict(HOLD if age_us < IN_HAND_US else SEND)
        place = self.place(label)
        if place is None:
            return Verdict(SEND)  # no incident can ever speak for it
        limit = HOLD_US
        for incident in self.incidents:
            if incident.closed_us is not None or not speaks_for(incident, place):
                continue
            if incident.id in self.told and incident.id not in self.late:
                return Verdict(WITHHOLD, incident.id)
            if incident.state == GATHERING:
                limit = IN_HAND_US
        return Verdict(HOLD if age_us < limit else SEND)

    def speaks(self, label: str) -> bool:
        """Whether an open incident has this item, told already or about to be."""

        place = self.place(label)
        return self.blind is not None or (
            place is not None
            and any(i.closed_us is None and speaks_for(i, place) for i in self.incidents)
        )

    def known(self, tz: tzinfo) -> list[str]:
        """The incidents the operator has received, open or lately over, one line each."""

        told = [i for i in self.incidents if i.id in self.told] if self.working else []
        return [describe(i, tz) for i in told]

    def record(self, incident: str, at_us: int, source: str, texts: list[str]) -> None:
        """Note what is about to be withheld. An error here means it must be sent."""

        from obi.core.audit import record_event

        assert self.db_path is not None
        store = IncidentStore(self.db_path)
        try:
            store.withhold(incident, at_us, source, texts)
        finally:
            store.close()
        for text in texts:
            record_event(
                "report",
                summary=f"withheld, told in {incident}: {text}"[:300],
                payload={"channel": "slack", "source": source, "body": text, "incident": incident},
                target=incident,
                outcome="suppressed",
            )


def speaks_for(incident: Incident, place: Place) -> bool:
    """Whether the incident's messages tell the operator that this item is down."""

    if set(place.sites) & incident.cut:
        return True
    if place.item == incident.origin:
        return True
    if incident.origin_kind == "link" and place.kind == "link":
        return "~".join(place.sites) == incident.origin
    member = incident.members.get(place.item)
    listed = incident.origin_kind in ("none", "hub", "homes", "internet", "view")
    return listed and member is not None and member.down


class Fold:
    """The pager's way to Slack: what an incident told is recorded there instead of sent."""

    def __init__(
        self,
        send: DeliverFn,
        *,
        state_dir: Path,
        load: Callable[[], Cover],
        now_us: int,
    ) -> None:
        self._send, self._load, self.now_us = send, load, now_us
        self._path, self._pager_path = state_dir / FOLD_STATE_FILE, state_dir / PAGER_STATE_FILE
        self._cover: Cover | None = None
        raw = load_json(self._path) or {}
        #: item → when its alert was first tried; item → the incident that told it; items sent
        self.first: dict[str, int] = dict(raw.get("first", {}))
        self.withheld: dict[str, str] = dict(raw.get("withheld", {}))
        self.sent: set[str] = set(raw.get("sent", []))

    @property
    def cover(self) -> Cover:
        if self._cover is None:
            self._cover = self._load()
        return self._cover

    def __call__(self, event: PagerEvent) -> tuple[bool, str | None]:
        try:
            return self._red(event) if event.kind == "red" else self._recovery(event)
        except Exception as exc:  # noqa: BLE001 — an alert is never lost to a fault in here
            logger.warning("folding failed, sending", extra={"error": repr(exc)})
            return self._send(event)

    def _red(self, event: PagerEvent) -> tuple[bool, str | None]:
        covered: list[tuple[PagerMember, str]] = []
        rest: list[PagerMember] = []
        hold = False
        for member in event.members:
            first = self.first.setdefault(member.key, self.now_us)
            verdict = Verdict(SEND)
            if member.signal in FOLDED_SIGNALS:
                verdict = self.cover.verdict(member.label, self.now_us - first)
            hold = hold or verdict.action == HOLD
            if verdict.action == WITHHOLD:
                covered.append((member, verdict.incident))
            else:
                rest.append(member)
        if hold:
            self._save()
            return False, HELD
        noted: list[tuple[PagerMember, str]] = []
        try:
            for incident in dict.fromkeys(name for _, name in covered):
                mine = [m for m, name in covered if name == incident]
                texts = [f"{m.label} {m.detail}".strip() for m in mine]
                self.cover.record(incident, self.now_us, "dashboard", texts)
                noted += [(m, incident) for m in mine]
        except Exception as exc:  # noqa: BLE001
            logger.warning("withheld alert not recorded, sending", extra={"error": repr(exc)})
            rest = [m for m in event.members if m not in [n for n, _ in noted]]
        if rest:
            ok, error = self._send(replace(event, members=tuple(rest)))
            if not ok:
                return ok, error
        for member, incident in noted:
            self.withheld[member.key] = incident
            self.sent.discard(member.key)
        for member in rest:
            self.withheld.pop(member.key, None)
            self.sent.add(member.key)
        for member in event.members:
            self.first.pop(member.key, None)
        self._save()
        return True, None

    def _recovery(self, event: PagerEvent) -> tuple[bool, str | None]:
        rest = list(event.members)
        if self.cover.working and any(m.key in self.withheld for m in rest):
            rest = [m for m in rest if m.key not in self.withheld]
            if event.scope == "incident":
                # The pager lets later symptoms of a link join in silence: they were not sent.
                rest = [m for m in rest if m.key in self.sent]
        if rest:
            ok, error = self._send(replace(event, members=tuple(rest)))
            if not ok:
                return ok, error
        for member in event.members:
            self.withheld.pop(member.key, None)
            self.first.pop(member.key, None)
            self.sent.discard(member.key)
        self._save()
        return True, None

    def _save(self) -> None:
        write_json_atomic(
            self._path,
            {"first": self.first, "withheld": self.withheld, "sent": sorted(self.sent)},
        )

    # --- before each pass ----------------------------------------------------------------------

    def release(self) -> list[str]:
        """Hand back to the pager what is still down after the incident that told it is over.

        Not when the service has merely stopped: what it told remains told.
        """

        try:
            return self._release()
        except Exception as exc:  # noqa: BLE001
            logger.warning("withheld alerts not reviewed", extra={"error": repr(exc)})
            return []
        finally:
            self._cover = None  # the pass itself judges by the state at its own time

    def _release(self) -> list[str]:
        raw: dict[str, Any] = load_json(self._pager_path) or {}
        items: dict[str, dict[str, Any]] = raw.get("items", {})
        down = {k for k, e in items.items() if "cleared_at_us" not in e and not e.get("seeded")}
        for known in (self.first, self.withheld):
            for key in [k for k in known if k not in items]:
                known.pop(key)  # recovered before it was sent, or no longer monitored
        self.sent &= set(items)
        if self.cover.working:
            places = set()
            for key in [k for k in self.withheld if k in down]:
                label = str(items[key].get("label", ""))
                if self.cover.speaks(label):
                    continue
                del self.withheld[key]
                place = self.cover.place(label)
                places.add(place.item if place else label)
        else:
            places = set()
        released = []
        for key in sorted(down - self.sent - set(self.withheld)) if places else []:
            label = str(items[key].get("label", ""))
            place = self.cover.place(label)
            if (place.item if place else label) in places and items[key].get("paged_at_us"):
                items[key]["paged_at_us"] = None
                items[key].pop("folded", None)
                self.first.pop(key, None)
                released.append(key)
        if released:
            write_json_atomic(self._pager_path, raw)
        self._save()
        return released
