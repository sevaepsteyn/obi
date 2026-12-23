"""Feature 145 phase 2: the silent service, driven by a fake clock, board and live log."""

from __future__ import annotations

import io
import json
import queue
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core import dash, logstore
from obi.core.config import ConfigError, IncidentsSettings, load_config
from obi.core.dash import Board, Item, Tile
from obi.core.incidents import service as svc
from obi.core.incidents.engine import CLOSED, HOUR, MINUTE, OPEN, SECOND, Rules
from obi.core.incidents.feed import LiveTail, parse_live
from obi.core.incidents.service import BLIND, LIVE_MODE, WAITING, IncidentService, LogSource
from obi.core.incidents.store import IncidentStore
from obi.core.maintenance import Maintenance, MaintenanceSettings
from tests.unit.incidents.test_incident_rules import NAMES, T0

GATEWAYS = [n for n in NAMES if n.endswith("-gw")]


def _line(at_us: int, host: str, topics: str, message: str) -> str:
    when = datetime.fromtimestamp(at_us / 1e6, UTC)
    return (
        f"{when:%b} {when.day:2d} {when:%H:%M:%S}.{when.microsecond:06d} {host} {topics} {message}"
    )


class World:
    """obi's surroundings: a log store, a dashboard, one collector's live log, and a clock."""

    def __init__(self, tmp_path: Path, **settings: Any) -> None:
        self.now = T0
        self.down: dict[str, int] = {}
        self.board_on = True
        self.home_red = False
        self.lines: queue.Queue[tuple[str, str]] = queue.Queue()
        self.log = logstore.connect(tmp_path / "logs.db")
        self.path = tmp_path / "incidents.db"
        self.logs_path = tmp_path / "logs.db"
        self.maintenance = Maintenance.build(MaintenanceSettings())
        self.settings = IncidentsSettings(db_path=self.path, **settings)
        self.audited: list[Any] = []
        self.explained = "obi has no internet"
        self.service = self.make()
        self.service.start(self.now)

    def make(self) -> IncidentService:
        return IncidentService(
            self.settings,
            IncidentStore(self.path),
            home="hub",
            tz=UTC,
            logs=LogSource(self.logs_path),
            board=self.board,
            lines=self.lines,
            maintenance=lambda: self.maintenance,
            explain=lambda: self.explained,
            audit=self.audited.append,
        )

    def board(self) -> Board | None:
        if not self.board_on:
            return None
        items = []
        for name in NAMES:
            red = name in self.down or (self.home_red and name in GATEWAYS)
            items.append(Item(name, name, "red" if red else "green", since_us=self.down.get(name)))
        at = self.now - self.now % MINUTE
        return Board(at, "green", [Tile("fleet", "green", items, 60)])

    def live(self, host: str, topics: str, message: str, at_us: int | None = None) -> None:
        self.lines.put(("c1", _line(at_us or self.now, host, topics, message)))

    def stored(self, host: str, topics: str, message: str, at_us: int | None = None) -> None:
        line = _line(at_us or self.now, host, topics, message)
        event = logstore.parse_line(
            datetime.fromtimestamp((at_us or self.now) / 1e6, UTC).date(), "c1", host, line, tz=UTC
        )
        assert event is not None
        logstore.ingest_events(self.log, [(event, None)])
        self.log.commit()

    def run(self, seconds: float, step: int = 10) -> list[Any]:
        effects = []
        end = self.now + int(seconds * SECOND)
        while self.now < end:
            self.now = min(self.now + step * SECOND, end)
            effects += self.service.cycle(self.now)
        return effects

    def relay_dies(self, send: Any) -> None:
        send("hub-gw", "netwatch,info", "event down [ hub-relay-60 ]", self.now)
        send("hub-gw", "netwatch,info", "event down [ hub-relay-70 ]", self.now + 1)

    def relay_returns(self, send: Any) -> None:
        send("hub-gw", "netwatch,info", "event up [ hub-relay-60 ]", self.now)
        send("hub-gw", "netwatch,info", "event up [ hub-relay-70 ]", self.now + 1)

    @property
    def incidents(self) -> list[Any]:
        return [i for i in self.service.engine.incidents if i.announced_us]


@pytest.fixture
def world(tmp_path: Path) -> World:
    world = World(tmp_path)
    world.run(60)
    return world


def test_a_live_outage_is_recorded_once_and_nothing_is_sent(world: World) -> None:
    started = world.now
    world.relay_dies(world.live)
    world.run(30)
    world.relay_dies(lambda h, t, m, at: world.stored(h, t, m, at - 30 * SECOND))
    world.run(180)
    (incident,) = world.incidents
    assert (incident.origin, incident.state) == ("relay", OPEN)
    assert incident.behind == ("alpha", "bravo")
    assert len(incident.timeline) == len(set(incident.timeline))
    assert incident.announced_us - started < 3 * MINUTE
    effects = world.service.store.effects(incident.id)
    assert effects and {state for *_, state in effects} == {"silent"}
    assert world.audited[0].params["stage"] == "silent"


def test_the_same_line_live_and_stored_is_one_event(world: World) -> None:
    at = world.now
    line = _line(at, "hub-gw", "netwatch,info", "event down [ hub-relay-60 ]")
    row = parse_live(line, "c1", datetime.fromtimestamp(at / 1e6, UTC), UTC)
    world.stored("hub-gw", "netwatch,info", "event down [ hub-relay-60 ]", at)
    ((_, stored),) = logstore.incident_rows_after(logstore.connect_readonly(world.logs_path), 0)
    assert row == stored
    assert parse_live("tail: file truncated", "c1", datetime.now(UTC), UTC) is None


def test_live_lines_around_midnight_and_new_year_get_the_right_day() -> None:
    before = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    after = datetime(2027, 1, 1, 0, 0, 2, tzinfo=UTC)
    line = _line(int(before.timestamp() * 1e6), "hub-gw", "netwatch,info", "event down [ x ]")
    row = parse_live(line, "c1", after, UTC)
    assert row is not None and row[1] == int(before.timestamp() * 1e6)


def test_it_resumes_after_a_restart_where_it_was(world: World) -> None:
    world.relay_dies(world.live)
    world.run(180)
    before = world.incidents[0]
    world.service.store.close()
    world.service = world.make()
    world.now += 30 * SECOND
    world.service.start(world.now)
    assert world.incidents == [before]
    world.relay_returns(world.stored)
    world.run(3 * 3600, step=30)
    (incident,) = world.incidents
    assert incident.id == before.id and incident.state == CLOSED
    # A finished incident keeps its number: the next one does not reuse it.
    assert world.service.engine.next_number > int(incident.id.split("-")[1])


def test_a_failed_write_loses_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.relay_dies(world.stored)
    store = world.service.store
    monkeypatch.setattr(store, "mark_seen", lambda _e: (_ for _ in ()).throw(OSError("full")))
    world.now += 10 * SECOND
    with pytest.raises(OSError, match="full"):
        world.service.cycle(world.now)
    monkeypatch.undo()
    world.service.start(world.now)
    world.run(180)
    assert [i.origin for i in world.incidents] == ["relay"]


def test_losing_the_path_home_is_not_an_outage(world: World) -> None:
    world.home_red = True
    world.run(600)
    assert world.service.status.mode == BLIND and world.incidents == []
    world.home_red = False
    world.run(60)
    assert world.service.status.mode == WAITING  # the logs of that time are not here yet
    world.stored("cedar-gw", "system,info", "all well")
    world.run(60)
    assert world.service.status.mode == LIVE_MODE and world.incidents == []
    ((start, end, reason),) = world.service.store.blind_periods(0, world.now)
    assert reason == "obi has no internet" and end is not None and end - start >= 9 * MINUTE


def test_an_outage_while_blind_is_recorded_with_its_own_times(world: World) -> None:
    world.home_red = True
    world.run(120)
    died = world.now
    world.run(3600, step=30)
    returned = world.now
    world.run(3600, step=30)
    world.home_red = False
    world.run(30)
    for text, at in (("down", died), ("up", returned)):
        world.stored("hub-gw", "netwatch,info", f"event {text} [ hub-relay-60 ]", at)
        world.stored("hub-gw", "netwatch,info", f"event {text} [ hub-relay-70 ]", at + 1)
    world.stored("hub-gw", "system,info", "logged in")
    world.run(60)
    (incident,) = world.incidents
    assert incident.origin == "relay" and incident.first_us == died
    assert incident.recovered_us is not None
    assert abs(incident.recovered_us - returned) < 10 * MINUTE


def test_a_home_restart_found_afterwards_says_the_power_failed(world: World) -> None:
    world.home_red = True
    world.run(600)
    world.home_red = False
    world.run(30)
    text = "router rebooted without proper shutdown, probably power outage"
    world.stored("hub-gw", "system,error,critical", text)
    world.run(60)
    ((_, _, reason),) = world.service.store.blind_periods(0, world.now)
    assert reason == "hub lost power"


def test_sleep_is_a_gap_not_an_outage(world: World) -> None:
    world.now += 2 * HOUR
    world.service.cycle(world.now)
    assert world.service.status.mode == WAITING
    world.run(13 * 60)  # no log sync comes: carry on without it
    assert world.service.status.mode == LIVE_MODE and world.incidents == []
    ((_, end, reason),) = world.service.store.blind_periods(0, world.now)
    assert reason == "obi was asleep" and end is not None


def test_a_stopped_dashboard_blinds_only_without_live_logs(world: World) -> None:
    world.board_on = False
    world.run(400)
    assert world.service.status.mode == BLIND


def test_the_dashboard_alone_finds_a_dead_gateway(world: World) -> None:
    world.down = {"cedar-gw": world.now}
    world.run(400)
    (incident,) = world.incidents
    assert incident.origin == "cedar"
    lines = len(incident.timeline)
    world.run(600)  # the board repeats itself every minute
    assert len(world.incidents[0].timeline) == lines


def test_equipment_in_maintenance_is_left_out(world: World) -> None:
    world.maintenance = Maintenance.build(MaintenanceSettings(sites=("relay",)))
    world.run(60)
    world.relay_dies(world.live)
    world.run(300)
    assert world.incidents == []


def test_a_shrunken_board_does_not_shrink_the_map(world: World) -> None:
    links = len(world.service.engine.sites.links)
    small = Board(world.now, "red", [Tile("fleet", "red", [Item("hub-gw", "hub-gw", "green")], 60)])
    world.service._remap([small], world.now)
    assert len(world.service.engine.sites.links) == links


# --- why obi cannot see --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("online", "states", "expected"),
    [
        (False, [], "obi has no internet"),
        (True, ["reachable", "reachable", "unreachable"], "tunnel"),
        (True, ["unreachable", "unreachable"], "hub is offline"),
        (True, [], "cannot tell why"),
    ],
)
def test_the_controller_tells_tunnel_from_site(
    monkeypatch: pytest.MonkeyPatch, online: bool, states: list[str], expected: str
) -> None:
    from obi.core.drivers import uisp
    from obi.core.models import Reachability, SourceOutcome

    devices = [
        SimpleNamespace(
            device=SimpleNamespace(identity=f"hub-ptp-{n}"), reachability=Reachability(state)
        )
        for n, state in enumerate(states)
    ]
    devices.append(SimpleNamespace(device=SimpleNamespace(identity="hubble"), reachability=None))
    report = SimpleNamespace(devices=devices, outcome=SourceOutcome.REACHABLE)
    monkeypatch.setattr(
        uisp, "UispController", lambda _s: SimpleNamespace(fetch=lambda **_k: report)
    )
    config: Any = SimpleNamespace(dash=None, uisp=object())
    assert expected in svc.explain_blind(config, "hub", online=lambda: online)


# --- the live log --------------------------------------------------------------------------------


def test_the_tail_only_reads_and_reports_refusal() -> None:
    calls: list[list[str]] = []

    def popen(command: list[str], **_kw: Any) -> Any:
        calls.append(command)
        text = "Permission denied (publickey).\nDec 23 00:00:01 hub-gw netwatch,info hi\n"
        return SimpleNamespace(stdout=io.StringIO(text), terminate=lambda: None, wait=lambda: 0)

    out: queue.Queue[tuple[str, str]] = queue.Queue()
    tail = LiveTail("c1.example.net", "/var/log/a b.log", out, user="reader", popen=popen)
    tail._follow()
    assert calls[0][-2:] == ["reader@c1.example.net", "tail -n 0 -F '/var/log/a b.log'"]
    assert out.get_nowait() == ("c1", "Dec 23 00:00:01 hub-gw netwatch,info hi\n")
    assert out.empty() and tail.state.connected


def test_the_loop_gives_up_after_repeated_failures(world: World) -> None:
    beats: list[int] = []

    def broken(_now: int) -> Any:
        raise sqlite3.OperationalError("disk I/O error")

    world.service.cycle = broken  # type: ignore[method-assign]
    code = svc.run(
        world.service, stop=lambda: False, beat=lambda: beats.append(1),
        clock=lambda: world.now / 1e6, pause=lambda _s: None,
    )  # fmt: skip
    assert code == 1 and beats == []


# --- settings, dashboard item and commands -------------------------------------------------------


def _config(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'[logs]\ndb_path = "{tmp_path}/logs.db"\nlog_tz = "UTC"\n'
        f'[dash]\nstate_dir = "{tmp_path}/dash"\n{extra}'
    )
    return path


def test_settings_default_to_off_and_silent(tmp_path: Path) -> None:
    assert load_config(_config(tmp_path, "")).incidents is None
    found = load_config(_config(tmp_path, '[incidents]\nhome_site = "Hub"\n')).incidents
    assert found is not None and (found.stage, found.home_site) == ("silent", "hub")


@pytest.mark.parametrize(
    "extra",
    [
        'home_site = "hub"\nstage = "fold"',
        'home_site = "hub"\nlive_collectors = ["c1"]',
        'home_site = "hub"\nlive_log = "/l"\nssh_user = "r"\nlive_collectors = ["-oX=y"]',
        'home_site = "hub"\nextra_links = ["hub"]',
        "",
    ],
)
def test_bad_settings_are_refused(tmp_path: Path, extra: str) -> None:
    with pytest.raises(ConfigError):
        load_config(_config(tmp_path, f"[incidents]\n{extra}\n"))


def test_the_dashboard_shows_the_recorder_but_never_red() -> None:
    from obi.core.service import interpret_heartbeat

    feed = dash.judge_incident_service(interpret_heartbeat(None, now=time.time()))
    assert (feed.name, feed.state) == ("incidents", "yellow")


def test_the_commands_and_the_tool_read_what_was_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from obi.core.toolset import _incidents_search

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = _config(
        tmp_path, f'[incidents]\nhome_site = "hub"\ndb_path = "{tmp_path}/incidents.db"\n'
    )
    empty = CliRunner().invoke(app, ["incidents", "list", "--scope", str(path)])
    assert empty.exit_code == 0 and "nothing recorded yet" in empty.output

    world = World(tmp_path)
    world.now = int(time.time() * 1e6) - HOUR
    world.service = world.make()
    world.service.store.conn.execute("DELETE FROM service")
    world.service.start(world.now)
    world.run(60)
    world.relay_dies(world.live)
    world.run(300)
    name = world.incidents[0].id

    listed = CliRunner().invoke(app, ["incidents", "list", "relay", "--scope", str(path)])
    assert "relay is down; behind it: alpha, bravo" in listed.output, listed.output
    shown = CliRunner().invoke(app, ["incidents", "show", name.lower(), "--scope", str(path)])
    assert "Would have done (silent):" in shown.output and "hub-relay-60" in shown.output

    ctx: Any = SimpleNamespace(config=load_config(path))
    assert "relay is down" in _incidents_search(ctx, {"about": "alpha", "since": "1d"})
    assert "Evidence:" in _incidents_search(ctx, {"id": name})
    assert "No incidents" in _incidents_search(ctx, {"about": "delta"})
    assert "Recording began" in _incidents_search(ctx, {})


def test_replaying_live_and_the_log_reach_the_same_answer(world: World) -> None:
    """The service and `obi incidents replay` are the same rules."""

    from obi.core.incidents.history import read_events
    from obi.core.incidents.replay import replay

    for _ in range(3):
        world.relay_dies(world.stored)
        world.run(1800, step=20)
        world.relay_returns(world.stored)
        world.run(5 * 3600, step=60)
    sites = world.service.engine.sites
    conn = logstore.connect_readonly(world.logs_path)
    rows = logstore.incident_rows(conn, T0, world.now)
    events = read_events(rows, sites, lambda _h, _n: True)
    again = replay(events, sites, Rules())
    told = [i for i in again.engine.incidents if i.announced_us]
    assert [(i.origin, i.first_us) for i in told] == [
        (i.origin, i.first_us) for i in world.service.store.find(since_us=0, until_us=world.now)
    ][::-1]
    assert json.loads(world.service.store.get("names") or "[]") == NAMES
