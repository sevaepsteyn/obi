"""Feature 145 US5: replay reads the stores and sends nothing."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core import dash, logstore
from obi.core.dash import Board, Item, Tile
from obi.core.incidents import history
from obi.core.maintenance import Maintenance, MaintenanceSettings
from tests.unit.incidents.test_incident_rules import NAMES


def test_replay_lists_the_outage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    now_us = int(time.time() * 1_000_000)
    items = [Item(key=n, label=n, state="green", detail="") for n in NAMES]
    (tmp_path / "dash").mkdir()
    dash.write_board(
        tmp_path / "dash", Board(now_us, "green", [Tile("fleet", "green", items, 60)])
    )
    config = tmp_path / "config.toml"
    config.write_text(
        f'[logs]\ndb_path = "{tmp_path}/logs.db"\n[dash]\nstate_dir = "{tmp_path}/dash"\n'
    )
    conn = logstore.connect(tmp_path / "logs.db")
    for n, message in enumerate(["event down [ hub-relay-60 ]", "event down [ hub-relay-70 ]"]):
        at = now_us - 3_600_000_000 + n
        conn.execute(
            "INSERT INTO logs (ts_us, ts_iso, host, topics, message, raw_line, collectors,"
            " dedup_key) VALUES (?, '', 'hub-gw', 'netwatch,info', ?, '', 'c1', ?)",
            (at, message, str(n)),
        )
    conn.commit()
    conn.close()
    command = ["incidents", "replay", "--since", "2h", "--home", "hub", "--scope", str(config)]
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 0, result.output
    assert "relay is down; behind it: alpha, bravo" in result.output
    assert "2 failure events gave 1 incidents" in result.output


def test_maintenance_and_ignored_names_are_not_events() -> None:
    allowed = history.allowed_by(Maintenance.build(MaintenanceSettings(sites=("cedar",))), ["shed"])
    assert allowed("hub-gw", "hub-relay-60")
    assert not allowed("hub-gw", "hub-cedar-60")
    assert not allowed("cedar-gw", "hub-relay-60")
    assert not allowed("Somewhere", "bravo-st-shed-05")
