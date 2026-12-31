"""Feature 164: the inbox tells every incident and forgets nothing nobody has seen."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
import time
from collections.abc import Iterator
from datetime import UTC
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from obi.cli import dash_tui as tui
from obi.cli.main import app
from obi.core.config import load_config
from obi.core.incidents.engine import HOUR, SECOND
from obi.core.incidents.inbox import Desk, Inbox, to_dict
from obi.core.incidents.store import IncidentStore
from obi.web.server import STATIC_DIR, create_server
from tests.unit.incidents.test_incident_rules import NAMES
from tests.unit.incidents.test_incident_service import World, _config


@pytest.fixture
def world(tmp_path: Path) -> World:
    world = World(tmp_path)
    world.run(60)
    return world


def _read(world: World, reader: str = "shared") -> Inbox:
    inbox = Desk(world.path, UTC, reader).read(world.now)
    assert inbox is not None
    return inbox


def _mark(world: World, inbox: Inbox, **kwargs: Any) -> None:
    Desk(world.path).mark({e.id: e.last for e in inbox.entries}, world.now, **kwargs)


def test_an_incident_is_new_until_seen_and_again_when_something_happens(world: World) -> None:
    assert _read(world) == Inbox()
    world.relay_dies(world.live)
    world.run(180)
    (entry,) = (inbox := _read(world)).entries
    assert entry.down and entry.new and entry.ended_us is None
    assert entry.headline.startswith("relay is down since ")
    assert "Cut off behind it: alpha, bravo" in entry.details
    assert "*" not in entry.headline and "circle" not in entry.headline

    _mark(world, inbox)
    world.down = {n: world.now for n in NAMES if n.startswith(("relay", "alpha", "bravo"))}
    assert _read(world).new == 0 and _read(world).entries[0].down
    world.run(3 * HOUR // SECOND, step=60)  # a reminder is not news
    assert len(_read(world).entries[0].news) > len(entry.news)
    assert _read(world).new == 0 and not _read(world).arrived(inbox.newest)

    world.down = {}
    world.relay_returns(world.live)
    world.run(3 * HOUR // SECOND, step=60)
    (over,) = _read(world).entries
    assert over.new and not over.down and over.ended_us
    assert "relay was down" in over.headline
    assert [n.text for n in over.news if n.new][-1].startswith("Back after ")
    assert _read(world).arrived(inbox.newest)


def test_marks_cover_only_what_was_shown_and_only_their_reader(world: World) -> None:
    world.relay_dies(world.live)
    world.run(180)
    shown = _read(world)
    world.relay_returns(world.live)
    world.run(3 * HOUR // SECOND, step=60)
    _mark(world, shown)  # sent from a page that had not heard of the recovery
    assert _read(world).new == 1

    latest = _read(world)
    Desk(world.path).mark({latest.entries[0].id: 2**62, "INC-9999": 5}, world.now)
    assert _read(world).new == 0
    marks = IncidentStore(world.path, readonly=True).marks("shared")
    assert list(marks) == [latest.entries[0].id] and marks[latest.entries[0].id] < 1000
    _mark(world, shown)  # an old page cannot move the mark back
    assert _read(world).new == 0
    assert _read(world, "someone").new == 1
    _mark(world, latest, seen=False)
    assert _read(world).new == 1


def test_a_store_from_before_the_inbox_starts_with_old_incidents_seen(world: World) -> None:
    world.relay_dies(world.live)
    world.run(180)
    world.relay_returns(world.live)
    world.run(5 * HOUR // SECOND, step=60)
    world.service.store.close()
    conn = sqlite3.connect(world.path)
    conn.execute("DROP TABLE read_marks")
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    assert len(_read(world).entries) == 1 and _read(world).new == 0


def test_a_quiet_list_is_not_taken_for_a_quiet_network(world: World) -> None:
    assert _read(world).warning is None
    late = Desk(world.path).read(world.now + HOUR)
    assert late is not None and "has not reported since" in (late.warning or "")
    world.service.store.blind_start(world.now - HOUR, "obi has no internet")
    assert "can't see the network" in (_read(world).warning or "")


# --- the command and the terminal ----------------------------------------------------------------


def _live_world(tmp_path: Path) -> tuple[World, Path]:
    path = _config(
        tmp_path, f'[incidents]\nhome_site = "hub"\ndb_path = "{tmp_path}/incidents.db"\n'
    )
    world = World(tmp_path)
    world.now = int(time.time() * 1e6) - 400 * SECOND
    world.service.store.conn.execute("DELETE FROM service")
    world.service.start(world.now)
    world.run(60)
    world.relay_dies(world.live)
    world.run(330)
    return world, path


def test_the_command_lists_and_marks(tmp_path: Path) -> None:
    _, path = _live_world(tmp_path)
    run = ["incidents", "inbox", "--scope", str(path)]
    first = CliRunner().invoke(app, [*run, "--seen"])
    assert "relay is down since" in first.output and "[new]" in first.output, first.output
    second = CliRunner().invoke(app, run)
    assert "relay is down since" in second.output and "[new]" not in second.output


def _screen(inbox: Inbox | None, view: tui.View, width: int = 100) -> str:
    lines = tui.frame(None, view, 0, width, 30, inbox=inbox)
    assert all(line.cell_len <= width for line in lines)
    return "\n".join(line.plain for line in lines)


def test_the_terminal_shows_and_marks_incidents(world: World) -> None:
    world.relay_dies(world.live)
    world.run(180)
    inbox, view = _read(world), tui.View()
    screen = _screen(inbox, view)
    assert "✖ NEW relay is down since" in screen and "i incidents" in screen
    assert tui.handle_key(view, "i", None, 100, 10)
    assert "Reported" in _screen(inbox, view)
    for key in ("down", "toggle", "a", "up", "pgdn"):
        assert tui.handle_key(view, key, None, 100, 10)
    seen = tui._mark_seen(Desk(world.path), inbox, world.now)
    assert seen is not None and "NEW" not in _screen(seen, tui.View())
    assert "relay is down since" in _screen(seen, tui.View())
    assert "incident" not in _screen(None, tui.View())


# --- the web -------------------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path: Path) -> Iterator[str]:
    _, path = _live_world(tmp_path)
    server = create_server(
        bind="127.0.0.1", port=0, export_path=tmp_path / "links.json",
        state_dir=tmp_path / "web", configs_app_config=load_config(path),
    )  # fmt: skip
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_the_web_routes(web: str) -> None:
    with httpx.Client(base_url=web, verify=False, timeout=5.0) as client:
        body = client.get("/api/incidents.json").json()
        (incident,) = body["incidents"]
        assert (body["store"], body["new"], incident["new"]) == ("ok", 1, True)
        assert incident["began"].startswith("20") and incident["ended"] is None

        def mark(payload: Any, **kwargs: Any) -> int:
            return client.post("/api/incidents-seen", json=payload, **kwargs).status_code

        for bad in (
            [], {}, {"incidents": []}, {"incidents": {"a": "x"}}, {"incidents": {"a": 2**70}},
            {"incidents": {"a": 1}, "seen": "no"},
        ):  # fmt: skip
            assert mark(bad) == 400, bad
        assert client.post("/api/incidents-seen").status_code == 400
        shown = {"incidents": {incident["id"]: incident["last"]}}
        assert mark(shown, headers={"Origin": "https://elsewhere.example"}) == 403
        assert client.get("/api/incidents.json").json()["new"] == 1
        assert mark(shown) == 200
        assert client.get("/api/incidents.json").json()["new"] == 0
        assert mark({**shown, "seen": False}) == 200
        assert client.get("/api/incidents.json").json()["new"] == 1
        assert client.post("/api/incidents.json").status_code == 405


def test_without_the_service_the_web_says_so(tmp_path: Path) -> None:
    from obi.web.data_api import handle_incidents_request

    class Capture:
        def __init__(self) -> None:
            self.wfile, self.body = self, b""

        def write(self, data: bytes) -> None:
            self.body += data

        def __getattr__(self, _name: str) -> Any:
            return lambda *_: None

    capture = Capture()
    handle_incidents_request(capture, None)  # type: ignore[arg-type]
    assert "incidents are off" in json.loads(capture.body)["hint"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_browser_alerts_once_and_only_on_arrivals(world: World) -> None:
    quiet = to_dict(_read(world), UTC)
    world.relay_dies(world.live)
    world.run(180)
    new = to_dict(_read(world), UTC)
    _mark(world, _read(world))
    seen = to_dict(_read(world), UTC)
    harness = Path(__file__).parents[2] / "web_harness" / "incidents_headless.mjs"

    def play(alerts: str, *payloads: Any) -> list[dict[str, Any]]:
        proc = subprocess.run(
            ["node", str(harness), str(STATIC_DIR / "incidents.js"), alerts, json.dumps(payloads)],
            capture_output=True, text=True, timeout=30, check=True,
        )  # fmt: skip
        result: list[dict[str, Any]] = json.loads(proc.stdout.strip().splitlines()[-1])
        return result

    steps = play("on", quiet, new, new, seen, new)
    assert [s["badge"] for s in steps] == ["", "▲ 1 new", "▲ 1 new", "▲ 1 open", "▲ 1 new"]
    assert [len(s["notes"]) for s in steps] == [0, 1, 0, 0, 0]  # marked new again: no alarm
    assert steps[1]["notes"][0].startswith("relay is down since")
    assert [s["title"] for s in steps[:2]] == ["obi", "(1) obi"]
    assert not play("on", new, new)[0]["notes"]  # already waiting when the page loaded
    assert not any(s["notes"] for s in play("off", quiet, new))
