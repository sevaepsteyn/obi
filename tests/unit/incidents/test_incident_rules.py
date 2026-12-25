"""Feature 145: the incident rules. Relay joins hub to site-a and site-b; hub is home."""

from __future__ import annotations

import random

import pytest

from obi.core.incidents.engine import (
    BLIP,
    CLOSED,
    HOUR,
    MERGED,
    MINUTE,
    OPEN,
    SECOND,
    Effect,
    Engine,
    Incident,
    Rules,
)
from obi.core.incidents.events import Event, classify
from obi.core.incidents.map import SiteMap
from obi.core.incidents.replay import replay

T0 = 1_787_000_000 * SECOND
NAMES = [
    "hub-gw", "relay-gw", "alpha-gw", "bravo-gw", "cedar-gw", "delta-gw",
    "hub-ptp-relay-60", "relay-ptp-hub-60", "hub-ptp-relay-70", "relay-ptp-alpha-60",
    "relay-ptp-alpha-05", "alpha-ptp-bravo-60", "hub-ptp-cedar-60", "hub-ptp-cedar-05",
    "hub-ptp-delta-60", "bravo-st-shed-05",
]  # fmt: skip


@pytest.fixture
def sites() -> SiteMap:
    return SiteMap.build(NAMES, home="hub")


_n = 0


def _row(at: float, host: str, topics: str, message: str, collectors: str = "c1"):  # type: ignore[no-untyped-def]
    global _n
    _n += 1
    return (f"k{_n}", T0 + int(at * SECOND), host, topics, message, collectors)


def _ev(sites: SiteMap, at: float, host: str, topics: str, message: str) -> Event:
    event = classify(_row(at, host, topics, message), sites)
    assert event is not None, message
    return event


def _watch(sites: SiteMap, at: float, host: str, name: str, word: str = "down") -> Event:
    return _ev(sites, at, host, "netwatch,info", f"event {word} [ {name} ]")


def _outage(sites: SiteMap, at: float, name: str, word: str = "started") -> Event:
    return _ev(sites, at, "Somewhere", "uisp,outage,outage", f"{name} outage {word}")


def _dash(sites: SiteMap, at: float, name: str, kind: str) -> Event:
    place = sites.locate(name)
    assert place is not None
    us = T0 + int(at * SECOND)
    return Event(f"d{at}{name}", us, "dash", kind, place, "unreachable", f"dash:{name}", name)


def _boot(sites: SiteMap, at: float, host: str = "relay-gw") -> Event:
    text = "router rebooted without proper shutdown, probably power outage"
    return _ev(sites, at, host, "system,error,critical", text)


def _relay_dies(sites: SiteMap, at: float = 0) -> list[Event]:
    return [
        _watch(sites, at, "hub-gw", "hub-relay-60"),
        _outage(sites, at + 37, "relay-ptp-hub-60"),
        _outage(sites, at + 37, "relay-ptp-alpha-60"),
        _outage(sites, at + 41, "relay-ptp-alpha-05"),
        _watch(sites, at + 50, "hub-gw", "hub-relay-70"),
    ]


def _relay_returns(sites: SiteMap, at: float) -> list[Event]:
    return [
        _watch(sites, at, "hub-gw", "hub-relay-60", "up"),
        _watch(sites, at + 5, "hub-gw", "hub-relay-70", "up"),
        _outage(sites, at + 60, "relay-ptp-alpha-60", "cleared after 8h"),
        _outage(sites, at + 65, "relay-ptp-alpha-05", "cleared after 8h"),
    ]


def _announced(engine: Engine) -> list[Incident]:
    return [i for i in engine.incidents if i.announced_us and i.state != MERGED]


def _sent(effects: list[tuple[int, Effect]]) -> list[str]:
    return [e.reason for _, e in effects if e.kind in ("post", "reply")]


def test_a_dead_relay_is_one_incident_in_any_order(sites: SiteMap) -> None:
    events = _relay_dies(sites)
    for seed in range(20):
        random.Random(seed).shuffle(events)
        engine = Engine(sites)
        for event in events:
            engine.step(event, T0 + 50 * SECOND)
        engine.tick(T0 + 96 * SECOND)
        (incident,) = _announced(engine)
        assert (incident.origin_kind, incident.origin) == ("site", "relay")
        assert incident.behind == ("alpha", "bravo") and incident.severity == "outage"
        assert incident.first_us == T0


def test_the_first_message_waits_for_quiet_but_not_for_long(sites: SiteMap) -> None:
    result = replay(_relay_dies(sites), sites)
    at, first = next((t, e) for t, e in result.effects if e.kind == "post")
    assert first.reason == "opened" and at - T0 <= 60 * SECOND


def test_unrelated_failures_stay_apart(sites: SiteMap) -> None:
    engine = Engine(sites)
    engine.step(_watch(sites, 0, "alpha-gw", "alpha-bravo-60"), T0)
    engine.step(_watch(sites, 1, "hub-gw", "hub-delta-60"), T0 + SECOND)
    engine.tick(T0 + 50 * SECOND)
    assert sorted(i.origin for i in _announced(engine)) == ["bravo", "delta"]


def test_sharing_only_a_healthy_hub_later_does_not_join(sites: SiteMap) -> None:
    engine = Engine(sites)
    engine.step(_watch(sites, 0, "hub-gw", "hub-cedar-05"), T0)
    engine.step(_watch(sites, 600, "hub-gw", "hub-delta-60"), T0 + 600 * SECOND)
    assert len(engine.incidents) == 2


def test_losing_one_of_two_links_is_not_an_outage(sites: SiteMap) -> None:
    result = replay([_watch(sites, 0, "hub-gw", "hub-cedar-05")], sites)
    (incident,) = _announced(result.engine)
    assert (incident.severity, incident.origin_kind) == ("degraded", "link")
    assert incident.origin == "cedar~hub~05" and incident.behind == ()


def test_losing_the_second_link_later_is_the_same_incident_grown(sites: SiteMap) -> None:
    events = [_watch(sites, 0, "hub-gw", "hub-cedar-05"),
              _watch(sites, 3600, "hub-gw", "hub-cedar-60")]  # fmt: skip
    result = replay(events, sites)
    (incident,) = _announced(result.engine)
    assert (incident.origin, incident.severity) == ("cedar", "outage")
    assert "now also cedar" in _sent(result.effects)


def test_a_brief_drop_is_recorded_and_not_sent(sites: SiteMap) -> None:
    events = [_watch(sites, 0, "hub-gw", "hub-delta-60"),
              _watch(sites, 8, "hub-gw", "hub-delta-60", "up")]  # fmt: skip
    result = replay(events, sites)
    assert [i.state for i in result.engine.incidents] == [BLIP] and result.effects == []


def test_the_finding_survives_a_piecemeal_recovery_and_gains_its_cause(sites: SiteMap) -> None:
    night = 8 * 3600
    events = [*_relay_dies(sites), *_relay_returns(sites, night), _boot(sites, night + 30)]
    result = replay(events, sites)
    (incident,) = _announced(result.engine)
    assert (incident.origin, incident.cause, incident.state) == ("relay", "power_loss", CLOSED)
    sent = _sent(result.effects)
    assert sent.count("opened") == sent.count("recovered") == sent.count("cause: power_loss") == 1
    reads = [e.reason for _, e in result.effects if e.kind == "read"]
    assert reads[-1] == "final" and len(reads) <= 6


def test_a_cause_logged_long_after_arrival_still_attaches(sites: SiteMap) -> None:
    result = replay([*_relay_dies(sites), *_relay_returns(sites, 1800)], sites)
    engine = result.engine
    late = engine.step(_boot(sites, 1830), T0 + 9 * HOUR)
    assert [e.kind for e in late] == ["update", "reply"]
    assert engine.step(_boot(sites, 1840), T0 + 9 * HOUR) == []


def test_an_old_line_never_opens_an_incident(sites: SiteMap) -> None:
    engine = Engine(sites)
    assert engine.step(_watch(sites, 0, "hub-gw", "hub-delta-60"), T0 + 5 * HOUR) == []
    assert engine.incidents == []


def test_a_lost_recovery_line_cannot_hold_an_incident_open(sites: SiteMap) -> None:
    engine = Engine(sites)
    engine.step(_watch(sites, 0, "hub-gw", "hub-delta-60"), T0)
    now = T0
    while (due := engine.next_due()) is not None and due < T0 + HOUR:
        now = due
        engine.tick(now)
    assert engine.incidents[0].state == CLOSED
    # The dashboard also seeing it down keeps it open however old the log line is.
    engine = Engine(sites)
    engine.step(_watch(sites, 0, "hub-gw", "hub-delta-60"), T0)
    engine.step(_dash(sites, 60, "hub-ptp-delta-60", "down"), T0 + MINUTE)
    engine.tick(T0 + HOUR)
    assert engine.incidents[0].state == OPEN


def test_repeated_failures_become_one_flapping_incident(sites: SiteMap) -> None:
    events = []
    for n in range(8):
        events += [_watch(sites, n * 900, "hub-gw", "hub-cedar-60"),
                   _watch(sites, n * 900 + 120, "hub-gw", "hub-cedar-60", "up")]  # fmt: skip
    result = replay(events, sites)
    assert len(result.engine.incidents) == 1
    sent = _sent(result.effects)
    assert sent.count("flapping") == 1 and len(sent) < 12
    assert "down again" not in sent[sent.index("flapping") :]
    assert sent[-1] == "recovered"


def test_everything_gone_is_obis_own_connection(sites: SiteMap) -> None:
    links = ["hub-relay-60", "hub-relay-70", "hub-cedar-60", "hub-cedar-05", "hub-delta-60"]
    events = [_watch(sites, n, "hub-gw", name) for n, name in enumerate(links)]
    (incident,) = _announced(replay(events, sites).engine)
    assert incident.origin_kind == "view"


def test_a_gateway_that_answers_takes_back_the_claim_that_its_site_is_down(sites: SiteMap) -> None:
    engine = Engine(sites)
    engine.step(_watch(sites, 0, "hub-gw", "hub-relay-60"), T0)
    engine.step(_watch(sites, 1, "relay-gw", "relay-alpha-60"), T0 + SECOND)
    assert engine.incidents[0].origin == "relay"
    engine.step(_dash(sites, 60, "relay-gw", "up"), T0 + MINUTE)
    assert engine.incidents[0].origin == "relay"  # too soon: ping has not missed enough yet
    engine.step(_dash(sites, 240, "relay-gw", "up"), T0 + 4 * MINUTE)
    incident = engine.incidents[0]
    assert (incident.origin_kind, incident.severity) == ("hub", "degraded")


def test_replay_is_repeatable(sites: SiteMap) -> None:
    events = [*_relay_dies(sites), *_relay_returns(sites, 900), *_relay_dies(sites, 5000)]
    first, second = replay(events, sites), replay(reversed(events), sites)
    assert first.effects == second.effects and first.engine.incidents == second.engine.incidents


def test_what_is_and_is_not_an_event(sites: SiteMap) -> None:
    ospf = "x { p2p 192.0.2.1%vlan9-peer-relay-60 } neighbor { router-id: 192.0.2.5 state: Full }"
    lost = classify(_row(0, "hub-gw", "route,ospf,info", f"{ospf} state change to Down"), sites)
    assert lost is not None and (lost.kind, lost.place.item) == ("down", "hub~relay~60")
    for topics, message, collectors in [
        ("netwatch,info", "event down [ hub-relay-60 ]", "unifi"),
        ("netwatch,info", "event down [ internet ]", "c1"),
        ("route,ospf,info", ospf.replace("Full", "Init") + " state change to TwoWay", "c1"),
        ("system,info,account", "user obi logged in from 192.0.2.9 via api", "c1"),
        ("interface,info", "ether3 link down", "c1"),
    ]:
        assert classify(_row(0, "hub-gw", topics, message, collectors), sites) is None, message
    down = _row(0, "hub-gw", "netwatch,info", "event down [ hub-relay-60 ]")
    assert classify(down, sites, lambda _host, _name: False) is None


def test_equipment_hanging_off_a_site_joins_but_does_not_open(sites: SiteMap) -> None:
    engine = Engine(sites)
    assert engine.step(_outage(sites, 0, "bravo-st-shed-05"), T0) == [] and not engine.incidents
    engine.step(_watch(sites, 1, "alpha-gw", "alpha-bravo-60"), T0 + SECOND)
    engine.step(_outage(sites, 5, "bravo-st-shed-05"), T0 + 5 * SECOND)
    assert "bravo-st-shed-05" in engine.incidents[0].members


def test_links_in_maintenance_are_not_paths() -> None:
    names = [*NAMES, "cedar-ptp-relay-60"]
    with_ring = SiteMap.build(names, home="hub")
    without = SiteMap.build(names, home="hub", excluded=lambda n: n == "cedar-ptp-relay-60")
    failed = {"hub~relay~60", "hub~relay~70"}
    assert with_ring.cut_off(failed) == frozenset()
    assert without.cut_off(failed) == {"relay", "alpha", "bravo"}


def test_a_merge_keeps_the_thread_the_operator_already_has() -> None:
    # A ring: hub-east-west-hub. Each loss alone cuts nothing; together they cut "far".
    names = ["hub-gw", "east-gw", "west-gw", "far-gw", "hub-ptp-east-60", "hub-ptp-west-60",
             "east-ptp-far-60", "west-ptp-far-60"]  # fmt: skip
    ring = SiteMap.build(names, home="hub")
    engine = Engine(ring)
    engine.step(_watch(ring, 0, "east-gw", "east-far-60"), T0)
    engine.tick(T0 + 5 * MINUTE)
    first = engine.incidents[0]
    assert (first.severity, first.announced_us is not None) == ("degraded", True)
    engine.step(_watch(ring, 1800, "west-gw", "west-far-60"), T0 + 1800 * SECOND)
    (live,) = [i for i in engine.incidents if i.state != MERGED]
    assert live is first and (live.origin, live.severity) == ("far", "outage")


def test_an_older_fault_past_a_dead_site_stays_its_own_incident(sites: SiteMap) -> None:
    result = replay([_watch(sites, 0, "alpha-gw", "alpha-bravo-60"),
                     *_relay_dies(sites, 3600)], sites)  # fmt: skip
    assert sorted(i.origin for i in _announced(result.engine)) == ["bravo", "relay"]


def test_a_sites_own_power_loss_corrects_the_origin(sites: SiteMap) -> None:
    # Only the far links were seen to drop, so the site past the relay looked like the origin.
    events = [_outage(sites, 0, "relay-ptp-alpha-60"), _outage(sites, 2, "relay-ptp-alpha-05")]
    engine = Engine(sites)
    for event in events:
        engine.step(event, event.at_us)
    engine.tick(T0 + MINUTE)
    assert engine.incidents[0].origin == "alpha"
    engine.step(_boot(sites, 3600), T0 + HOUR)
    incident = engine.incidents[0]
    assert (incident.origin, incident.behind) == ("relay", ("alpha", "bravo"))


def test_a_restart_loop_on_the_way_back_does_not_move_the_blame(sites: SiteMap) -> None:
    back = 8 * 3600
    again = [_watch(sites, back + 600, "relay-gw", "relay-alpha-60"),
             _watch(sites, back + 602, "relay-gw", "relay-alpha-05"),
             _watch(sites, back + 700, "relay-gw", "relay-alpha-60", "up"),
             _watch(sites, back + 700, "relay-gw", "relay-alpha-05", "up")]  # fmt: skip
    events = [*_relay_dies(sites), *_relay_returns(sites, back), *again]
    (incident,) = _announced(replay(events, sites).engine)
    assert (incident.origin, incident.behind) == ("relay", ("alpha", "bravo"))


def test_a_record_that_starts_and_ends_at_once_leaves_nothing_down(sites: SiteMap) -> None:
    pair = [_outage(sites, 0, "hub-ptp-delta-60", "cleared after 1d"),
            _outage(sites, 0, "hub-ptp-delta-60")]  # fmt: skip
    assert [i.state for i in replay(pair, sites).engine.incidents] == [BLIP]


def test_a_short_drop_of_a_spare_link_is_not_announced(sites: SiteMap) -> None:
    events = [_watch(sites, 0, "hub-gw", "hub-cedar-60"),
              _watch(sites, 200, "hub-gw", "hub-cedar-60", "up")]  # fmt: skip
    result = replay(events, sites)
    assert [i.state for i in result.engine.incidents] == [BLIP] and result.effects == []


def test_a_wide_failure_takes_in_sites_the_map_cannot_connect() -> None:
    links = ["hub-relay-60", "hub-relay-70", "hub-cedar-60", "hub-cedar-05", "hub-delta-60"]
    names = [*NAMES, "isle-gw", "islet-gw", "isle-ptp-islet-05"]
    sites = SiteMap.build(names, home="hub")
    events = [_watch(sites, 1 + n / 10, "hub-gw", name) for n, name in enumerate(links)]
    for at in (0, 3):  # seen before the wide failure is recognised, or after
        lone = _watch(sites, at, "isle-gw", "isle-islet-05")
        assert len(_announced(replay([*events, lone], sites).engine)) == 1


def test_equipment_still_off_does_not_hold_the_incident_open(sites: SiteMap) -> None:
    events = [*_relay_dies(sites), _outage(sites, 45, "bravo-st-shed-05"),
              *_relay_returns(sites, 900)]  # fmt: skip
    (incident,) = _announced(replay(events, sites).engine)
    assert incident.recovered_us is not None and incident.recovered_us < T0 + 1000 * SECOND


def test_a_separate_failure_during_a_long_outage_is_its_own_incident(sites: SiteMap) -> None:
    later = 6 * 3600
    events = [*_relay_dies(sites), _watch(sites, later, "hub-gw", "hub-cedar-60"),
              _watch(sites, later + 1, "hub-gw", "hub-cedar-05"),
              _watch(sites, later + 2, "hub-gw", "hub-delta-60")]  # fmt: skip
    first, second = _announced(replay(events, sites).engine)
    assert (first.origin, first.behind) == ("relay", ("alpha", "bravo"))
    assert set(second.members) == {"cedar~hub~60", "cedar~hub~05", "delta~hub~60"}


RADIOS = ["hub-ptp-relay-60", "relay-ptp-alpha-60", "relay-ptp-alpha-05", "alpha-ptp-bravo-60",
          "hub-ptp-cedar-60", "hub-ptp-cedar-05", "hub-ptp-delta-60"]  # fmt: skip


def _controller_blind(sites: SiteMap, at: float, back: float) -> list[Event]:
    lost = [_outage(sites, at + n / 100, r) for n, r in enumerate(RADIOS)]
    return lost + [_outage(sites, back, r, "cleared after 7m") for r in RADIOS]


def test_losing_the_internet_is_not_losing_the_network(sites: SiteMap) -> None:
    (incident,) = _announced(replay(_controller_blind(sites, 0, 420), sites).engine)
    assert (incident.origin_kind, incident.severity) == ("internet", "degraded")
    assert incident.behind == ()
    # A short one is only recorded; the dashboard's internet tile reports it.
    assert _announced(replay(_controller_blind(sites, 0, 200), sites).engine) == []


def test_the_internet_dropping_during_an_outage_stays_separate(sites: SiteMap) -> None:
    events = [*_relay_dies(sites), *_controller_blind(sites, 3 * 3600, 3 * 3600 + 420)]
    engine = Engine(sites)
    for event in events[:12]:
        while (due := engine.next_due()) is not None and due <= event.at_us:
            engine.tick(due)
        engine.step(event, event.at_us)
    outage = engine.incidents[0]
    assert (outage.origin, outage.behind, outage.merged_into) == ("relay", ("alpha", "bravo"), None)


def test_a_router_seeing_the_loss_makes_it_a_real_outage(sites: SiteMap) -> None:
    lost = [_outage(sites, n / 100, r) for n, r in enumerate(RADIOS)]
    watch = [_watch(sites, 5 + n, "hub-gw", name) for n, name in enumerate(
        ["hub-relay-60", "hub-relay-70", "hub-cedar-60", "hub-cedar-05", "hub-delta-60"]
    )]  # fmt: skip
    (incident,) = _announced(replay([*lost, *watch], sites).engine)
    assert (incident.origin_kind, incident.severity) == ("view", "outage")


def test_a_dead_relay_seen_only_by_the_controller_is_not_the_internet(sites: SiteMap) -> None:
    radios = ["hub-ptp-relay-60", "hub-ptp-relay-70", "relay-ptp-alpha-60", "relay-ptp-alpha-05",
              "alpha-ptp-bravo-60"]  # fmt: skip
    events = [_outage(sites, n / 100, r) for n, r in enumerate(radios)]
    (incident,) = _announced(replay(events, sites).engine)
    assert (incident.origin, incident.severity) == ("relay", "outage")


def _internet(sites: SiteMap, at: float, word: str = "down") -> list[Event]:
    return [_watch(sites, at, "hub-gw", "hub-google", word),
            _watch(sites, at + 10, "hub-internet-gw", "hub-internet-cloudflare", word)]  # fmt: skip


@pytest.fixture
def wired() -> SiteMap:
    return SiteMap.build([*NAMES, "hub-internet-gw"], home="hub")


def test_home_routers_losing_the_internet_is_said_so(wired: SiteMap) -> None:
    events = [*_internet(wired, 0), *_controller_blind(wired, 30, 300),
              *_internet(wired, 180, "up")]  # fmt: skip
    (incident,) = _announced(replay(events, wired).engine)
    assert (incident.origin_kind, incident.behind) == ("internet", ())
    assert len(replay(events, wired).engine.incidents) == 1


def test_one_failing_probe_is_not_the_internet(wired: SiteMap) -> None:
    lone = [_watch(wired, 0, "hub-gw", "hub-google"), _watch(wired, 1, "hub-gw", "hub-cloudflare")]
    assert replay(lone, wired).engine.incidents == []
    far = _row(0, "relay-gw", "netwatch,info", "event down [ relay-google ]")
    assert classify(far, wired) is None


def test_a_relay_dying_while_the_internet_is_down_is_still_found(wired: SiteMap) -> None:
    events = [*_internet(wired, 0), *_relay_dies(wired, 30), *_internet(wired, 900, "up")]
    kinds = {(i.origin_kind, i.origin) for i in _announced(replay(events, wired).engine)}
    assert kinds == {("internet", "hub"), ("site", "relay")}


def test_a_site_that_is_back_is_not_down_because_one_link_stayed_off(sites: SiteMap) -> None:
    """2026-12-23: a relay returned without one of its two radios to hub."""

    engine = Engine(sites)
    for event in _relay_dies(sites):
        engine.step(event, event.at_us)
    engine.tick(T0 + 2 * MINUTE)
    back = [e for e in _relay_returns(sites, 3600) if "relay-70" not in e.text]
    for event in back:
        engine.step(event, event.at_us)
    engine.tick(T0 + HOUR + 10 * MINUTE)
    assert len(engine.incidents) == 1  # it may yet fail again
    engine.tick(T0 + HOUR + 30 * MINUTE)
    outage, rest = engine.incidents
    assert outage.recovered_us is not None and outage.left == ("hub~relay~70",)
    assert (rest.origin_kind, rest.severity) == ("link", "degraded")
    engine.tick(T0 + HOUR + 40 * MINUTE)
    assert rest.announced_us is not None
    engine.step(_watch(sites, 7200, "hub-gw", "hub-relay-70", "up"), T0 + 2 * HOUR)
    for minute in range(5, 40, 5):
        engine.tick(T0 + 2 * HOUR + minute * MINUTE)
    assert rest.state == CLOSED and outage.state == CLOSED


def test_a_site_still_cut_off_is_not_back(sites: SiteMap) -> None:
    engine = Engine(sites)
    for event in _relay_dies(sites):
        engine.step(event, event.at_us)
    engine.step(_dash(sites, 120, "relay-gw", "down"), T0 + 2 * MINUTE)
    engine.tick(T0 + 2 * MINUTE)
    engine.step(_outage(sites, 3600, "relay-ptp-alpha-60", "cleared after 1h"), T0 + HOUR)
    engine.tick(T0 + HOUR + 20 * MINUTE)
    assert engine.incidents[0].state == OPEN and engine.incidents[0].origin == "relay"


def test_an_outage_began_when_the_site_was_lost_not_with_the_first_link(sites: SiteMap) -> None:
    engine = Engine(sites)
    engine.step(_watch(sites, 0, "hub-gw", "hub-relay-60"), T0)
    engine.tick(T0 + 6 * MINUTE)
    (incident,) = engine.incidents
    assert incident.began_us == T0
    engine.step(_watch(sites, 540, "hub-gw", "hub-relay-70"), T0 + 9 * MINUTE)
    engine.tick(T0 + 10 * MINUTE)
    assert incident.origin == "relay" and incident.began_us == T0 + 9 * MINUTE


DAY = 24 * 3600


def _night(sites: SiteMap, at: float) -> list[Event]:
    """The relay goes dark for an hour. Its 70 GHz link was, and stays, broken."""

    seventy = "hub~relay~70"
    return [e for e in (*_relay_dies(sites, at), *_relay_returns(sites, at + 3600))
            if e.place.item != seventy]  # fmt: skip


def test_a_standing_fault_keeps_its_own_incident_through_outages(sites: SiteMap) -> None:
    broken = _dash(sites, 0, "hub-ptp-relay-70", "down")
    events = [broken, *_night(sites, DAY), _boot(sites, DAY + 3500), *_night(sites, 2 * DAY)]
    engine = replay(events, sites).engine
    link, *outages = _announced(engine)
    assert (link.origin, link.severity, link.first_us) == ("hub~relay~70", "degraded", T0)
    assert link.state == OPEN and link.cause is None and list(link.members) == ["hub~relay~70"]
    assert [(i.origin, i.behind) for i in outages] == [("relay", ("alpha", "bravo"))] * 2
    assert all(i.state == CLOSED and "hub~relay~70" not in i.members for i in outages)
    assert outages[0].cause == "power_loss"


def test_a_standing_fault_that_flickers_during_an_outage_stays_apart(sites: SiteMap) -> None:
    engine = Engine(sites)
    engine.step(_watch(sites, 0, "hub-gw", "hub-relay-70"), T0)
    engine.tick(T0 + 6 * MINUTE)
    for event in _relay_dies(sites, DAY):
        if event.place.item != "hub~relay~70":
            engine.step(event, event.at_us)
    engine.tick(T0 + 24 * HOUR + 2 * MINUTE)
    for at, word in ((DAY + 300, "up"), (DAY + 330, "down")):
        engine.step(_watch(sites, at, "hub-gw", "hub-relay-70", word), T0 + at * SECOND)
    link, outage = _announced(engine)
    assert (link.origin, link.severity, link.cut) == ("hub~relay~70", "degraded", frozenset())
    assert outage.origin == "relay" and "hub~relay~70" not in outage.members


def test_a_standing_fault_absorbed_earlier_is_taken_out(sites: SiteMap) -> None:
    engine = Engine(sites, Rules(standing_us=99 * 24 * HOUR))  # the rule as it was
    for event in [_dash(sites, 0, "hub-ptp-relay-70", "down"), *_night(sites, DAY)[:4]]:
        engine.step(event, event.at_us)
        engine.tick(event.at_us)
    now = T0 + 25 * HOUR
    engine.tick(now)
    assert ["hub~relay~70" in i.members for i in _announced(engine)] == [True]
    engine.rules = Rules()
    engine.part_standing(now)
    engine.part_standing(now)
    outage, link = engine.incidents
    assert outage.origin == "relay" and "hub~relay~70" not in outage.members
    assert (link.origin, link.severity, link.first_us) == ("hub~relay~70", "degraded", T0)
    assert [e.reason for e in engine.tick(now + 6 * MINUTE) if e.incident == link.id
            and e.kind == "post"] == ["opened"]  # fmt: skip


def test_a_restart_days_later_does_not_explain_a_standing_fault(sites: SiteMap) -> None:
    events = [_dash(sites, 0, "hub-ptp-relay-70", "down"), _boot(sites, DAY)]
    (link,) = _announced(replay(events, sites).engine)
    assert link.cause is None and link.state == OPEN
