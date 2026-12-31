"""The incident rules (feature 145): no clock, no I/O, no model.

:meth:`Engine.step` takes an event, :meth:`Engine.tick` the time; both return the effects someone
else must carry out. The live service, the tests and ``replay`` run this same code. ``now_us`` is
when obi learned something, ``Event.at_us`` when it happened; they differ when logs arrive late.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from obi.core.incidents.events import CAUSE, UP, Event
from obi.core.incidents.map import Place, SiteMap

SECOND = 1_000_000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE

GATHERING, OPEN, RECOVERING, SETTLING = "gathering", "open", "recovering", "settling"
CLOSED, BLIP, MERGED = "closed", "blip", "merged"
LIVE = (GATHERING, OPEN, RECOVERING, SETTLING)


@dataclass(frozen=True)
class Rules:
    """Every waiting time in one place (plan: "How it waits for more information")."""

    quiet_us: int = 15 * SECOND
    max_gather_us: int = 45 * SECOND
    #: Nobody is cut off, so a short drop of a spare link is recorded, not announced.
    degraded_us: int = 5 * MINUTE
    #: This many sites lost at once is one event, even for sites the map cannot connect.
    wide_sites: int = 4
    wide_us: int = 10 * SECOND
    burst_us: int = 60 * SECOND
    read_quiet_us: int = 20 * SECOND
    healthy_us: int = 5 * MINUTE
    settle_us: int = 15 * MINUTE
    reopen_us: int = 30 * MINUTE
    flap_count: int = 3
    flap_window_us: int = 6 * HOUR
    flap_healthy_us: int = 2 * HOUR
    #: A log-only "down" nothing else confirms: its "up" line may never have been written (R3).
    log_only_us: int = 10 * MINUTE
    #: A "down" line this old describes the past; it may explain an incident but not open one.
    stale_us: int = 15 * MINUTE
    #: Two of home's routers losing their internet probes this close together: it is the internet.
    probe_us: int = 5 * MINUTE
    late_cause_us: int = 24 * HOUR
    #: A failure that cut nobody off and has lasted this long is a problem of its own (156).
    standing_us: int = 6 * HOUR
    max_readings: int = 6


@dataclass(frozen=True)
class Effect:
    kind: str  # "post" | "update" | "reply" | "read"
    incident: str
    reason: str


@dataclass
class Sensor:
    source: str
    down_us: int
    seen_us: int
    up_us: int | None = None


@dataclass
class Member:
    item: str
    kind: str
    sites: tuple[str, ...]
    fault: str
    backbone: bool = True
    sensors: dict[str, Sensor] = field(default_factory=dict)

    @property
    def down(self) -> bool:
        return any(s.up_us is None for s in self.sensors.values())

    @property
    def down_us(self) -> int:
        return min(s.down_us for s in self.sensors.values())


@dataclass
class Incident:
    id: str
    first_us: int
    seen_us: int
    changed_us: int
    state: str = GATHERING
    members: dict[str, Member] = field(default_factory=dict)
    origin_kind: str = "none"  # site | link | device | homes | hub | view | internet | none
    origin: str = ""
    behind: tuple[str, ...] = ()
    told: set[str] = field(default_factory=set)  # sites the operator already knows are affected
    severity: str = "degraded"
    announced_us: int | None = None
    healthy_us: int | None = None
    recovered_us: int | None = None
    close_us: int | None = None
    closed_us: int | None = None
    read_us: int | None = None
    remind_us: int | None = None
    readings: int = 0
    reopens: list[int] = field(default_factory=list)
    flapping: bool = False
    merged_into: str | None = None
    cause: str | None = None
    cause_text: str = ""
    timeline: list[tuple[int, str]] = field(default_factory=list)
    #: Every site that was cut off can be reached again, though some link may still be down.
    back: bool = False
    cut_us: int | None = None  # when something was first cut off
    left: tuple[str, ...] = ()  # what was still down at recovery; it has its own incident now

    @property
    def down(self) -> bool:
        """Equipment that stays off after its site is back does not hold an incident open."""

        return not self.back and any(m.down and m.backbone for m in self.members.values())

    @property
    def began_us(self) -> int:
        """When what it is called began. A link may have failed hours before its site was lost."""

        if self.cut_us is not None and self.cut_us - self.first_us > 5 * MINUTE:
            return self.cut_us
        return self.first_us

    @property
    def cut(self) -> frozenset[str]:
        origin = (self.origin,) if self.origin_kind == "site" else ()
        return frozenset((*origin, *self.behind))


class Engine:
    def __init__(self, sites: SiteMap, rules: Rules | None = None) -> None:
        self.sites = sites
        self.rules = rules or Rules()
        self.incidents: list[Incident] = []
        self.next_number = 1
        self._probes: dict[str, Event] = {}  # home's internet probes that are down
        self._alive: dict[str, int] = {}  # gateways the dashboard saw answering, and when

    # --- events ------------------------------------------------------------------------------

    def step(self, event: Event, now_us: int) -> list[Effect]:
        if event.place.kind == "internet":
            return self._probe(event, now_us)
        return self._apply(event, now_us)

    @property
    def internet_down(self) -> bool:
        """Two routers at home agree. One probe failing is that target's trouble."""

        times: dict[str, int] = {}
        for sensor, event in self._probes.items():
            times.setdefault(sensor.split(":")[0], event.at_us)
        return len(times) > 1 and max(times.values()) - min(times.values()) <= self.rules.probe_us

    def dump_probes(self) -> list[dict[str, object]]:
        return [asdict(event) for event in self._probes.values()]

    def load_probes(self, saved: list[dict[str, Any]]) -> None:
        for raw in saved:
            place = raw["place"]
            raw = {**raw, "place": Place(place["item"], place["kind"], tuple(place["sites"]))}
            self._probes[raw["sensor"]] = Event(**raw)

    def _probe(self, event: Event, now_us: int) -> list[Effect]:
        if event.kind == UP:
            self._probes.pop(event.sensor, None)
            return self._apply(event, now_us)
        self._probes[event.sensor] = event
        if not self.internet_down:
            return []
        effects = []
        for down in sorted(self._probes.values(), key=lambda e: (e.at_us, e.key)):
            effects += self._apply(down, now_us)
        return effects

    def _apply(self, event: Event, now_us: int) -> list[Effect]:
        if event.kind == CAUSE:
            return self._cause(event, now_us)
        if event.kind == UP:
            return self._up(event, now_us)
        for incident in self.incidents:
            known = incident.members.get(event.place.item) if incident.state in LIVE else None
            sensor = known.sensors.get(event.sensor) if known else None
            if sensor is not None and sensor.up_us is None:
                return []  # the dashboard repeats itself every minute
        found = self._joins(event)
        if not found:
            # Equipment that hangs off a site keeps its present alerts; it joins, never opens.
            # The dashboard speaks of now, however long ago the failure began.
            old = event.source != "dash" and now_us - event.at_us > self.rules.stale_us
            if old or not self.sites.is_backbone(event.place):
                return []
            found = [self._open(event, now_us)]
        target = min(found, key=lambda i: (i.first_us, i.id))
        effects: list[Effect] = []
        for other in found:
            if other is not target:
                effects += self._merge(other, target, now_us)
        member = target.members.get(event.place.item)
        new = member is None or not member.down
        if member is None:
            place = event.place
            backbone = self.sites.is_backbone(place)
            member = Member(place.item, place.kind, place.sites, event.fault, backbone)
            target.members[place.item] = member
        sensor = member.sensors.get(event.sensor)
        if sensor is not None and sensor.up_us is not None and event.at_us <= sensor.up_us:
            return effects  # older than the recovery already seen
        if sensor is None or sensor.up_us is not None:
            member.sensors[event.sensor] = Sensor(event.source, event.at_us, now_us)
        target.first_us = min(target.first_us, event.at_us)
        self._note(target, event)
        if new:
            effects += self._failed_again(target, now_us)
            effects += self._changed(target, now_us)
        return effects

    def _open(self, event: Event, now_us: int) -> Incident:
        incident = Incident(f"INC-{self.next_number:04d}", event.at_us, now_us, now_us)
        self.next_number += 1
        self.incidents.append(incident)
        return incident

    def _note(self, incident: Incident, event: Event) -> None:
        incident.timeline.append((event.at_us, event.text))

    def _stands(self, incident: Incident, at_us: int) -> bool:
        """Broken for hours before ``at_us`` and cut nothing off: no part of what follows."""

        old = at_us - incident.first_us >= self.rules.standing_us
        return old and incident.state in LIVE and not incident.cut

    def part_standing(self, now_us: int) -> None:
        """Take out of an outage the links that had stood broken before it (recorded before 156)."""

        for incident in list(self.incidents):
            if incident.state not in LIVE or incident.cut_us is None:
                continue
            limit = incident.cut_us - self.rules.standing_us
            for item, member in list(incident.members.items()):
                if member.kind == "link" and member.down and member.down_us <= limit:
                    del incident.members[item]
                    self._split({item: member}, now_us, f"was down before {incident.id}")

    def _joins(self, event: Event) -> list[Incident]:
        rules, sites = self.rules, set(event.place.sites)
        found = []
        for incident in self.incidents:
            if event.place.item in incident.members and self._stands(incident, event.at_us):
                return [incident]
        for incident in self.incidents:
            if incident.state == MERGED or not incident.members:
                continue
            finished = incident.state in (SETTLING, CLOSED, BLIP)
            if finished and event.at_us - (incident.recovered_us or 0) > rules.reopen_us:
                continue
            same = bool(sites & incident.cut) or any(
                event.place.item == m.item
                or (
                    m.down
                    and event.place.kind == m.kind == "link"
                    and event.place.sites == m.sites
                    and not self._stands(incident, event.at_us)
                )
                for m in incident.members.values()
            )
            apart = abs(event.at_us - incident.first_us)
            internet = "internet" in incident.members
            local = not internet and event.place.kind != "internet"
            burst = apart <= rules.burst_us and any(
                local and self._near(sites) & self._near(m.sites) for m in incident.members.values()
            )
            if internet and event.source == "controller" and incident.members["internet"].down:
                burst = True  # the cloud controller cannot see anything now
            if apart <= rules.wide_us:
                blind = incident.origin_kind == "internet" and event.source == "controller"
                burst = burst or blind or len(self._towers(incident.cut)) >= rules.wide_sites
            if same or (burst and not finished):
                found.append(incident)
        # Already explained by an outage: that settles it, and joins nothing else to it.
        inside = [i for i in found if sites & i.cut]
        # A failure the routers saw too is not the controller losing sight of it.
        seen = [i for i in found if "internet" not in i.members]
        return inside or seen or found

    def _towers(self, sites: frozenset[str]) -> frozenset[str]:
        """Without the home routers among them: they follow their site and prove nothing."""

        return sites - self.sites.homes.keys()

    def _near(self, sites: Iterable[str]) -> set[str]:
        """Home routers of one site that fail together have a common cause: treat them as one."""

        homes = self.sites.homes
        return {f"homes:{homes[s]}" if s in homes else s for s in sites}

    def _merge(self, source: Incident, target: Incident, now_us: int) -> list[Effect]:
        for item, member in source.members.items():
            if item in target.members:
                target.members[item].sensors.update(member.sensors)
            else:
                target.members[item] = member
        target.first_us = min(target.first_us, source.first_us)
        target.timeline = sorted(target.timeline + source.timeline)
        target.readings = max(target.readings, source.readings)
        target.cause = target.cause or source.cause
        target.cause_text = target.cause_text or source.cause_text
        announced = source.announced_us is not None
        source.state, source.merged_into, source.closed_us = MERGED, target.id, now_us
        source.read_us = source.remind_us = source.close_us = None
        return [Effect("reply", source.id, f"merged into {target.id}")] if announced else []

    def _up(self, event: Event, now_us: int) -> list[Effect]:
        effects: list[Effect] = []
        if event.source == "dash" and event.place.kind == "device":
            self._alive[event.place.item] = event.at_us
            for incident in self.incidents:
                effects += self._take_back(incident, event, now_us)
        for incident in self.incidents:
            member = incident.members.get(event.place.item)
            if incident.state not in LIVE or member is None or not member.down:
                continue
            # A working link settles it for every sensor; one device answering only for its own.
            whole = event.proves or (event.source == "dash" and event.place.kind == "device")
            names = list(member.sensors) if whole else [event.sensor]
            for name in names:
                sensor = member.sensors.get(name)
                if sensor and sensor.up_us is None and event.at_us >= sensor.down_us:
                    sensor.up_us = event.at_us
            self._note(incident, event)
            if not member.down:
                effects += self._changed(incident, now_us, judge=False)
        return effects

    def _take_back(self, incident: Incident, event: Event, now_us: int) -> list[Effect]:
        """The gateway of a site called down is answering, and nothing there has recovered."""

        site = event.place.sites[0]
        links = [m for m in incident.members.values() if m.kind == "link" and site in m.sites]
        claimed = incident.state in (GATHERING, OPEN) and incident.origin_kind == "site"
        if not claimed or incident.origin != site or not all(m.down for m in links):
            return []
        if event.place.item in incident.members or site in self._dark(incident):
            return []
        incident.severity, incident.origin_kind, incident.behind = "degraded", "none", ()
        return self._changed(incident, now_us)

    def _cause(self, event: Event, now_us: int) -> list[Effect]:
        """A device explaining itself, usually after it is back (R5)."""

        site = event.place.sites[0]
        for incident in reversed(self.incidents):
            end = incident.recovered_us
            if incident.state in (BLIP, MERGED) or now_us - event.at_us > self.rules.late_cause_us:
                continue
            if event.at_us < incident.first_us - 5 * MINUTE or self._stands(incident, event.at_us):
                continue
            if end is not None and event.at_us > end + self.rules.settle_us:
                continue
            touched = {s for m in incident.members.values() for s in m.sites}
            if site != incident.origin and site not in touched:
                continue
            self._note(incident, event)
            if event.fault == "power_loss" and site != incident.origin and incident.cut:
                # The site says it went dark itself: it is the origin, whatever the links implied.
                others = incident.cut - {site}
                incident.origin_kind, incident.origin = "site", site
                incident.behind = tuple(sorted(others))
            # A second restart, or one at a site further along, does not change the cause.
            if incident.cause == "power_loss" or (incident.cause and incident.origin != site):
                return []
            changed = incident.cause != event.fault
            incident.cause, incident.cause_text = event.fault, event.text
            if not changed or incident.announced_us is None:
                return []
            effects = [Effect("update", incident.id, "cause")]
            if not incident.flapping:
                effects.append(Effect("reply", incident.id, f"cause: {event.fault}"))
            return effects
        return []

    # --- what it means -----------------------------------------------------------------------

    def _failed(self, *, without: Incident | None = None) -> set[str]:
        return {
            m.item
            for i in self.incidents
            if i.state in LIVE and i is not without
            for m in i.members.values()
            if m.down
        }

    def _changed(self, incident: Incident, now_us: int, *, judge: bool = True) -> list[Effect]:
        incident.changed_us = now_us
        incident.back = self._reconnected(incident)
        effects: list[Effect] = []
        if incident.down:
            if judge:  # parts coming back one by one say nothing new about what failed
                self._judge(incident)
                effects += self._merge_overlaps(incident, now_us)
                if incident.state == MERGED:
                    return effects
            incident.healthy_us = None
        else:
            incident.healthy_us = now_us
            if incident.state == OPEN:
                incident.state = RECOVERING
        if incident.announced_us is None:
            return effects
        effects.append(Effect("update", incident.id, "changed"))
        incident.read_us = now_us + self.rules.read_quiet_us
        grown = self._towers(incident.cut) - incident.told
        incident.told |= grown
        if incident.down and grown and not incident.flapping:
            effects.append(Effect("reply", incident.id, f"now also {', '.join(sorted(grown))}"))
        return effects

    def _reconnected(self, incident: Incident) -> bool:
        """An outage is over when nothing is cut off, even if a spare link stays down."""

        if not incident.cut or incident.origin_kind in ("internet", "view"):
            return False
        if not any(not m.down for m in incident.members.values()):
            return False
        # A home router may stay off, or start slowly, after its site is back.
        lost = self._towers(incident.cut) or incident.cut
        return not lost & self.sites.cut_off(self._failed(), self._dark(incident))

    def _hand_over(self, incident: Incident, now_us: int) -> None:
        """What is still down after an outage becomes an incident of its own."""

        rest = {k: m for k, m in incident.members.items() if m.down and m.backbone}
        if not incident.back or not rest:
            return
        for item in rest:
            del incident.members[item]
        self._split(rest, now_us, f"still down after {incident.id}")

    def _split(self, members: dict[str, Member], now_us: int, note: str) -> None:
        other = Incident(
            f"INC-{self.next_number:04d}", min(m.down_us for m in members.values()), now_us, now_us
        )
        self.next_number += 1
        other.members = members
        other.timeline.append((now_us, note))
        self.incidents.append(other)
        self._judge(other)

    def _judge(self, incident: Incident) -> None:
        """Name the failed part nearest to what still works; everything past it is behind it."""

        failed = [m for m in incident.members.values() if m.down and m.backbone]
        if "internet" in incident.members:
            incident.origin_kind, incident.origin = "internet", self.sites.home
            incident.severity, incident.behind = "outage", ()
            return
        if self._controller_blind(incident):
            incident.origin_kind, incident.origin = "internet", self.sites.home
            incident.severity, incident.behind = "degraded", ()
            return
        everything = self._failed()
        cut = self.sites.cut_off(everything, self._dark(incident)) - self.sites.cut_off(
            self._failed(without=incident)
        )
        if not self._towers(cut):
            cut = frozenset()  # home routers alone are not an outage of the network
        # What another incident has lost since is not this one's doing.
        for other in self.incidents:
            lost = other is not incident and other.state in LIVE and other.cut
            if lost and self._stands(incident, other.began_us):
                cut -= other.cut
        if incident.origin_kind == "internet":
            pass  # a router has now seen a neighbour go: judge afresh
        elif not cut and incident.severity == "outage":
            return  # a link dropping again while a site recovers is not a new, smaller failure
        elif cut < incident.cut:
            return  # nor is part of it failing again
        incident.severity = "outage" if cut else "degraded"
        if not cut:
            incident.cut_us = None
        elif incident.cut_us is None:
            incident.cut_us = max(m.down_us for m in failed)
        if cut:
            total = len(self.sites.cut_off(self.sites.links))
            near = self.sites.neighbours(self.sites.home)
            if len(near) > 1 and near <= cut and 2 * len(cut) > total:
                incident.origin_kind, incident.origin = "view", self.sites.home
                incident.behind = tuple(sorted(cut))
                return
            edge = sorted(s for s in cut if self.sites.neighbours(s) - cut)
            one = len(edge) == 1
            if one:
                incident.origin_kind, incident.origin = "site", edge[0]
            else:
                self._name_shared(incident, failed)
                if incident.origin_kind == "hub" and incident.origin in cut:
                    incident.origin_kind, one = "site", True
            incident.behind = tuple(sorted(cut - {incident.origin} if one else cut))
            return
        incident.behind = ()
        self._name_shared(incident, failed)

    def _name_shared(self, incident: Incident, failed: list[Member]) -> None:
        """Nothing singles out a failed site: name what the failures have in common, if anything."""

        shared = set.intersection(*(set(m.sites) for m in failed))
        if len(failed) == 1:
            incident.origin_kind, incident.origin = failed[0].kind, failed[0].item
        elif len(shared) == 2:
            incident.origin_kind, incident.origin = "link", "~".join(sorted(shared))
        elif len(shared) == 1:
            incident.origin_kind, incident.origin = "hub", next(iter(shared))
        elif len(near := self._near(s for m in failed for s in m.sites)) == 1:
            incident.origin_kind, incident.origin = "homes", next(iter(near)).removeprefix("homes:")
        else:
            incident.origin_kind, incident.origin = "none", ""

    def _controller_blind(self, incident: Incident) -> bool:
        """The controller is in the cloud: with the internet down it reports every radio lost.

        Many sites at once on its word alone, while no router saw a neighbour go, is that, unless
        one dead site would explain all of it.
        """

        down: list[Member] = []
        for other in self.incidents:
            near = abs(other.first_us - incident.first_us) <= self.rules.wide_us
            if other.state not in LIVE or not (other is incident or near):
                continue
            members = [m for m in other.members.values() if m.down]
            reports = [s for m in members for s in m.sensors.values() if s.up_us is None]
            if all(s.source == "controller" for s in reports):
                down += members
            elif other is incident:
                return False
        touched = {site for m in down for site in m.sites}
        if len(touched) < self.rules.wide_sites:
            return False
        for site in touched - {self.sites.home}:
            behind = self.sites.cut_off((), {site})
            if all(site in m.sites or set(m.sites) <= behind for m in down):
                return False
        return True

    def _dark(self, incident: Incident) -> set[str]:
        """A site whose links to different places dropped together is down, not each link.

        This is what names the site before ping has confirmed anything. Seeing its gateway answer
        afterwards takes the claim back.
        """

        links = [m for m in incident.members.values() if m.down and m.kind == "link"]
        found = set()
        for site in {s for m in links for s in m.sites} - {self.sites.home}:
            here = [m for m in links if site in m.sites]
            times = sorted(m.down_us for m in here)
            together = times[-1] - times[0] <= self.rules.burst_us
            gateways = self.sites.gateways.get(site, set())
            # Ping needs a couple of misses before it says so: only a later answer counts.
            answered = any(self._alive.get(g, 0) > times[-1] + 3 * MINUTE for g in gateways)
            far = {s for m in here for s in m.sites} - {site}
            if len(far) > 1 and together and not answered:
                found.add(site)
        return found

    def _merge_overlaps(self, incident: Incident, now_us: int) -> list[Effect]:
        """Two incidents that turn out to share a cut-off part are one (FR-007)."""

        effects: list[Effect] = []
        for other in list(self.incidents):
            if other is incident or other.state not in (GATHERING, OPEN, RECOVERING):
                continue
            blind = incident.origin_kind == "internet" and all(
                s.source == "controller" for m in other.members.values() for s in m.sensors.values()
            )
            wide = blind or len(self._towers(incident.cut)) >= self.rules.wide_sites
            if wide and abs(other.first_us - incident.first_us) <= self.rules.wide_us:
                effects += self._merge(other, incident, now_us)
                continue
            if not all(set(m.sites) & incident.cut for m in other.members.values()):
                continue
            if self._stands(other, incident.began_us):
                continue
            later = other.first_us >= incident.first_us - self.rules.burst_us
            if not later and other.severity == "outage":
                continue  # that site was already down for its own reason
            # An older failure belongs only if the cut depends on it: the first of two links.
            if not later and incident.cut <= self.sites.cut_off(
                self._failed(without=other), self._dark(incident)
            ):
                continue
            if other.announced_us is not None and incident.announced_us is None:
                # Keep the thread the operator already has.
                effects += self._merge(incident, other, now_us)
                return effects + self._changed(other, now_us)
            effects += self._merge(other, incident, now_us)
            self._judge(incident)
        return effects

    # --- time --------------------------------------------------------------------------------

    def _failed_again(self, incident: Incident, now_us: int) -> list[Effect]:
        if incident.state == RECOVERING:
            incident.state = OPEN
            return []
        if incident.state not in (SETTLING, CLOSED, BLIP):
            return []
        brief = incident.announced_us is None
        incident.state = GATHERING if brief else OPEN
        incident.recovered_us = incident.close_us = incident.closed_us = None
        incident.left = ()
        incident.reopens.append(now_us)
        recent = [t for t in incident.reopens if now_us - t <= self.rules.flap_window_us]
        if len(recent) >= self.rules.flap_count and not incident.flapping:
            incident.flapping = True
            incident.remind_us = now_us + self.rules.flap_window_us
            if brief:  # each drop was too short to report; together they are not
                incident.state, incident.announced_us = OPEN, now_us
                return [Effect("post", incident.id, "flapping")]
            return [Effect("reply", incident.id, "flapping")]
        if brief:
            incident.seen_us = now_us
            return []
        incident.remind_us = now_us + HOUR
        return [Effect("reply", incident.id, "down again")]

    def _due(self, incident: Incident) -> list[int]:
        rules = self.rules
        if incident.state not in LIVE:
            return []
        due = [t for t in (incident.read_us, incident.close_us) if t is not None]
        if incident.state == GATHERING:
            if incident.healthy_us is not None:
                due.append(incident.healthy_us + rules.burst_us)
            elif incident.severity == "outage":
                quiet = incident.changed_us + rules.quiet_us
                due.append(min(quiet, incident.seen_us + rules.max_gather_us))
            else:
                due.append(incident.seen_us + rules.degraded_us)
        if incident.state == OPEN and incident.remind_us is not None:
            due.append(incident.remind_us)
        if incident.state == RECOVERING and incident.healthy_us is not None:
            wait = rules.flap_healthy_us if incident.flapping else rules.healthy_us
            due.append(incident.healthy_us + wait)
        if incident.down and all(
            s.source != "dash"
            for m in incident.members.values()
            for s in m.sensors.values()
            if s.up_us is None
        ):
            newest = max(
                s.seen_us
                for m in incident.members.values()
                for s in m.sensors.values()
                if s.up_us is None
            )
            due.append(newest + rules.log_only_us)
        return due

    def next_due(self) -> int | None:
        return min((t for i in self.incidents for t in self._due(i)), default=None)

    def tick(self, now_us: int) -> list[Effect]:
        effects: list[Effect] = []
        for incident in list(self.incidents):
            for _ in range(8):  # one state may lead straight to the next
                due = min(self._due(incident), default=None)
                if due is None or due > now_us:
                    break
                effects += self._advance(incident, due, now_us)
        return effects

    def _advance(self, incident: Incident, due: int, now_us: int) -> list[Effect]:
        rules = self.rules
        if incident.read_us is not None and incident.read_us <= now_us:
            incident.read_us = None
            return self._read(incident, "changed")
        if incident.state == SETTLING:
            # Not sooner: failing again within this time belongs to the same incident, whole.
            self._hand_over(incident, now_us)
            incident.state, incident.closed_us, incident.close_us = CLOSED, now_us, None
            return [*self._read(incident, "final", last=True), Effect("update", incident.id, "end")]
        if incident.state == RECOVERING:
            incident.left = tuple(
                sorted(k for k, m in incident.members.items() if m.down and m.backbone)
            )
            ups = [s.up_us for m in incident.members.values() for s in m.sensors.values()]
            incident.recovered_us = max(u for u in ups if u is not None)
            incident.state, incident.close_us = SETTLING, now_us + rules.settle_us
            incident.flapping, incident.remind_us = False, None
            return [Effect("reply", incident.id, "recovered")]
        if incident.state == GATHERING and incident.healthy_us is not None:
            self._hand_over(incident, now_us)
            incident.state, incident.closed_us = BLIP, now_us
            incident.recovered_us = incident.healthy_us
            return []
        if incident.state == GATHERING:
            incident.state, incident.announced_us = OPEN, now_us
            incident.told |= incident.cut
            incident.read_us = now_us
            incident.remind_us = now_us + HOUR if incident.severity == "outage" else None
            return [Effect("post", incident.id, "opened")]
        if incident.remind_us is not None and incident.remind_us <= now_us:
            incident.remind_us = now_us + (rules.flap_window_us if incident.flapping else 12 * HOUR)
            return [Effect("reply", incident.id, "still flapping" if incident.flapping else "open")]
        # Only log lines still claim a failure, and nothing has confirmed it.
        for member in incident.members.values():
            for sensor in member.sensors.values():
                if sensor.up_us is None:
                    sensor.up_us = due
        incident.timeline.append((due, "no recovery line seen; nothing else reports it down"))
        return self._changed(incident, now_us)

    def _read(self, incident: Incident, trigger: str, *, last: bool = False) -> list[Effect]:
        # One reading is always kept back for the end, when the cause is usually known.
        limit = self.rules.max_readings - (0 if last else 1)
        if incident.announced_us is None or incident.readings >= limit:
            return []
        incident.readings += 1
        return [Effect("read", incident.id, trigger)]
