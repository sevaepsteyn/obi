"""Liveness: the slack heartbeat file and its interpretation (features 081, 139)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from obi.core import service as svc


def test_heartbeat_loop_refreshes_while_connected(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    hb = svc.Heartbeat(path, name="slack", interval=0.05)
    hb.start()
    try:
        first = svc.read_heartbeat(path)
        assert first is not None
        time.sleep(0.16)  # let the beat loop tick at least once
        later = svc.read_heartbeat(path)
        assert later is not None and later.ts >= first.ts and later.connected is True
    finally:
        hb.stop()


def test_heartbeat_write_read_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "slack.heartbeat.json"
    hb = svc.Heartbeat(path, name="slack")
    hb.start()
    try:
        record = svc.read_heartbeat(path)
        assert record is not None
        assert record.name == "slack"
        assert record.pid == os.getpid()
        assert record.connected is True
    finally:
        hb.stop()
    # stop() marks disconnected so `status` reports "not connected"
    after = svc.read_heartbeat(path)
    assert after is not None and after.connected is False


def test_interpret_heartbeat_states() -> None:
    now = 1000.0
    assert svc.interpret_heartbeat(None, now=now).state == "unknown"

    fresh = svc.HeartbeatRecord("slack", 1, connected=True, ts=now - 5)
    assert svc.interpret_heartbeat(fresh, now=now).state == "connected"

    wedged = svc.HeartbeatRecord("slack", 1, connected=True, ts=now - 999)
    verdict = svc.interpret_heartbeat(wedged, now=now)
    assert verdict.state == "wedged" and verdict.age_s is not None and verdict.age_s > 900

    disconnected = svc.HeartbeatRecord("slack", 1, connected=False, ts=now - 5)
    assert svc.interpret_heartbeat(disconnected, now=now).state == "disconnected"


def test_read_heartbeat_missing_or_corrupt(tmp_path: Path) -> None:
    assert svc.read_heartbeat(tmp_path / "absent.json") is None
    corrupt = tmp_path / "bad.json"
    corrupt.write_text("{ not json")
    assert svc.read_heartbeat(corrupt) is None
    incomplete = tmp_path / "partial.json"
    incomplete.write_text('{"name": "slack"}')
    assert svc.read_heartbeat(incomplete) is None


# --- feature 139: the beacon carries the real connection state (contract B1–B6) ---------------


def _raw(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_beacon_without_a_reported_state_beats_connected(tmp_path: Path) -> None:
    # B1: a service that never calls set_connected (the radio station) is unchanged.
    path = tmp_path / "radio.heartbeat.json"
    hb = svc.Heartbeat(path, name="radio", interval=0.05)
    hb.start()
    try:
        first = svc.read_heartbeat(path)
        time.sleep(0.16)
        record = svc.read_heartbeat(path)
        assert first is not None and record is not None
        assert record.ts > first.ts  # the loop really beat, it is not just start()'s write
        assert record.connected is True and record.since == first.since
    finally:
        hb.stop()


def test_set_connected_writes_a_change_immediately(tmp_path: Path) -> None:
    path = tmp_path / "slack.heartbeat.json"
    hb = svc.Heartbeat(path, name="slack", interval=3600.0)  # the periodic beat never fires
    hb.start()
    try:
        started = svc.read_heartbeat(path)
        assert started is not None and started.connected is True and started.since is not None

        time.sleep(0.02)
        hb.set_connected(False)
        down = svc.read_heartbeat(path)
        assert down is not None and down.connected is False
        assert down.since is not None and down.since > started.since

        # B2: repeating the current state writes nothing and keeps `since`.
        before = path.stat().st_mtime_ns
        time.sleep(0.02)
        hb.set_connected(False)
        assert path.stat().st_mtime_ns == before

        time.sleep(0.02)
        hb.set_connected(True)
        up = svc.read_heartbeat(path)
        assert up is not None and up.connected is True
        assert up.since is not None and up.since > down.since
    finally:
        hb.stop()


def test_periodic_beats_repeat_the_reported_state_and_since(tmp_path: Path) -> None:
    path = tmp_path / "slack.heartbeat.json"
    hb = svc.Heartbeat(path, name="slack", interval=0.05)
    hb.start()
    try:
        hb.set_connected(False)
        first = svc.read_heartbeat(path)
        assert first is not None
        time.sleep(0.16)
        later = svc.read_heartbeat(path)
        # B3: a later beat (newer ts) still says "not connected", since the same moment.
        assert later is not None and later.ts > first.ts
        assert later.connected is False and later.since == first.since
    finally:
        hb.stop()


def test_stop_keeps_since_when_already_disconnected(tmp_path: Path) -> None:
    path = tmp_path / "slack.heartbeat.json"
    hb = svc.Heartbeat(path, name="slack", interval=3600.0)
    hb.start()
    hb.set_connected(False)
    down = svc.read_heartbeat(path)
    time.sleep(0.02)
    hb.stop()
    after = svc.read_heartbeat(path)
    assert down is not None and after is not None
    assert after.connected is False and after.since == down.since


def test_beacon_file_is_compatible_in_both_directions(tmp_path: Path) -> None:
    # B4 — old file, new reader: no `since` key.
    old = tmp_path / "old.json"
    old.write_text('{"name": "slack", "pid": 7, "connected": true, "ts": 100.0}')
    record = svc.read_heartbeat(old)
    assert record is not None and record.since is None and record.connected is True
    # A malformed `since` is ignored rather than rejecting the record.
    for bad in ('"soon"', "true", "null"):
        odd = tmp_path / "odd.json"
        odd.write_text(
            f'{{"name": "slack", "pid": 7, "connected": false, "ts": 1.0, "since": {bad}}}'
        )
        parsed = svc.read_heartbeat(odd)
        assert parsed is not None and parsed.since is None

    # New file, old reader: the four keys the pre-139 reader indexes are present and typed.
    path = tmp_path / "new.json"
    hb = svc.Heartbeat(path, name="slack", interval=3600.0)
    hb.start()
    hb.stop()
    data = _raw(path)
    assert {"name", "pid", "connected", "ts"} <= set(data)
    assert isinstance(data["connected"], bool) and isinstance(data["ts"], float)


def test_interpret_heartbeat_reports_how_long_a_running_service_is_down() -> None:
    now = 1000.0
    # B5: fresh beat + disconnected + since ⇒ the outage duration.
    down = svc.HeartbeatRecord("slack", 1, connected=False, ts=now - 3, since=now - 40)
    verdict = svc.interpret_heartbeat(down, now=now)
    assert verdict.state == "disconnected" and verdict.down_s == 40.0

    # A stale disconnected record is a STOPPED service: no duration, as before 139.
    stopped = svc.HeartbeatRecord("slack", 1, connected=False, ts=now - 999, since=now - 999)
    verdict = svc.interpret_heartbeat(stopped, now=now)
    assert verdict.state == "disconnected" and verdict.down_s is None

    # A pre-139 record carries no `since`.
    legacy = svc.HeartbeatRecord("slack", 1, connected=False, ts=now - 3)
    assert svc.interpret_heartbeat(legacy, now=now).down_s is None

    # Connected and wedged verdicts never carry a duration.
    up = svc.HeartbeatRecord("slack", 1, connected=True, ts=now - 3, since=now - 500)
    assert svc.interpret_heartbeat(up, now=now).down_s is None


def _status_line(record: dict[str, object], *, running: bool = True) -> str:
    from obi.cli.main import _liveness_line
    from obi.core.config import Config

    spec = svc.slack_spec()  # XDG_STATE_HOME is a per-test temp dir (conftest)
    spec.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
    spec.heartbeat_path.write_text(json.dumps(record), encoding="utf-8")
    pid = os.getpid() if running else None
    state = svc.LaunchdState(installed=True, loaded=running, pid=pid, last_exit=None)
    return _liveness_line(spec, state, Config())


def test_status_line_shows_how_long_a_running_listener_is_disconnected() -> None:
    # B6: the incident's lie was "connected (9s ago)" for a listener deaf for 32 hours.
    now = time.time()
    line = _status_line(
        {"name": "slack", "pid": 1, "connected": False, "ts": now - 2, "since": now - 95}
    )
    assert "not connected" in line and "for 1m 3" in line

    line = _status_line({"name": "slack", "pid": 1, "connected": True, "ts": now - 2, "since": 1.0})
    assert "connected" in line and "not connected" not in line


def test_status_line_for_a_stopped_listener_is_unchanged() -> None:
    now = time.time()
    line = _status_line(
        {"name": "slack", "pid": 1, "connected": False, "ts": now - 900, "since": now - 900}
    )
    assert line == "liveness: [yellow]not connected[/yellow]"
    legacy = _status_line({"name": "slack", "pid": 1, "connected": False, "ts": now - 2})
    assert legacy == "liveness: [yellow]not connected[/yellow]"
    # Just stopped: stop() wrote a fresh record, but no process is running — not an outage.
    just_stopped = _status_line(
        {"name": "slack", "pid": 1, "connected": False, "ts": now - 1, "since": now - 1},
        running=False,
    )
    assert just_stopped == "liveness: [yellow]not connected[/yellow]"


def test_beacon_stops_vouching_when_the_service_stops_reporting(tmp_path: Path) -> None:
    # With a report TTL the beat is not proof on its own: a service whose check loop has
    # stopped calling set_connected() must not keep reading "connected".
    path = tmp_path / "slack.heartbeat.json"
    hb = svc.Heartbeat(path, name="slack", interval=0.05, report_ttl=0.15)
    hb.start()
    try:
        for _ in range(6):  # reports keep arriving: stays connected well past the TTL
            time.sleep(0.05)
            hb.set_connected(True)
        record = svc.read_heartbeat(path)
        assert record is not None and record.connected is True

        time.sleep(0.4)  # the reports stop
        silent = svc.read_heartbeat(path)
        assert silent is not None and silent.connected is False

        hb.set_connected(True)  # the loop resumes
        back = svc.read_heartbeat(path)
        assert back is not None and back.connected is True
    finally:
        hb.stop()


def test_beacon_without_a_ttl_never_expires(tmp_path: Path) -> None:
    path = tmp_path / "radio.heartbeat.json"
    hb = svc.Heartbeat(path, name="radio", interval=0.05)
    hb.start()
    try:
        time.sleep(0.3)
        record = svc.read_heartbeat(path)
        assert record is not None and record.connected is True
    finally:
        hb.stop()
