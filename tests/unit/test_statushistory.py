"""Feature 144: every dashboard state change is kept once, and never breaks the dashboard."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core import dash, statushistory
from obi.core.audit import AuditTrail
from obi.core.config import DashSettings
from obi.core.dash import Board, Item, Tile
from obi.core.prompt import build_system_prompt, watch_system_prompt
from obi.core.toolset import (
    BUDGETED_LIVE_TOOL_NAMES,
    ToolContext,
    _status_history,
    build_chat_tools,
    build_radio_tools,
    build_watch_tools,
)
from tests.fakes import chat_config
from tests.unit.test_dash_cycle import NOW_US, _config, _FakeDriver

T0 = 1_787_000_000_000_000
MIN = 60_000_000


def _board(at_us: int, *items: Item, signal: str = "fleet") -> Board:
    return Board(at_us, "green", [Tile(signal, "green", list(items), 60)])


def _item(state: str, *, key: str = "relay-gw", since_us: int | None = None) -> Item:
    return Item(key=key, label=key, state=state, detail=f"is {state}", since_us=since_us)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return statushistory.connect(tmp_path / "history.db")


def _find(conn: sqlite3.Connection, start: int = T0 - 10 * MIN, end: int = T0 + 999 * MIN,
          **kw: object) -> statushistory.History:  # fmt: skip
    return statushistory.search(conn, since_us=start, until_us=end, **kw)  # type: ignore[arg-type]


def test_an_outage_is_kept_with_its_own_times(conn: sqlite3.Connection) -> None:
    statushistory.record_board(conn, _board(T0, _item("green")))
    down_at, up_at = T0 + 30_000_000, T0 + 10 * MIN - 5_000_000
    for minute in range(1, 11):
        since = up_at if minute == 10 else down_at
        state = "green" if minute == 10 else "red"
        statushistory.record_board(conn, _board(T0 + minute * MIN, _item(state, since_us=since)))
    down, up = _find(conn).changes
    assert (down.old, down.new, down.at_us) == ("green", "red", down_at)
    assert (up.old, up.new, up.at_us) == ("red", "green", up_at)
    assert up.held_s == (up_at - down_at) / 1e6


def test_first_board_is_a_starting_point(conn: sqlite3.Connection) -> None:
    assert statushistory.record_board(conn, _board(T0, _item("red", since_us=T0 - 5 * MIN))) == 0
    found = _find(conn, T0 - MIN)
    assert not found.changes
    assert [(o.label, o.state, o.since_us) for o in found.opening] == [
        ("relay-gw", "red", T0 - 5 * MIN)
    ]


def test_a_repeated_or_older_board_records_nothing(conn: sqlite3.Connection) -> None:
    statushistory.record_board(conn, _board(T0, _item("green")))
    assert statushistory.record_board(conn, _board(T0 + MIN, _item("red"))) == 1
    assert statushistory.record_board(conn, _board(T0 + MIN, _item("green"))) == 0
    assert statushistory.record_board(conn, _board(T0, _item("green"))) == 0
    assert len(_find(conn).changes) == 1


def test_state_at_the_window_start(conn: sqlite3.Connection) -> None:
    statushistory.record_board(conn, _board(T0, _item("green")))
    statushistory.record_board(conn, _board(T0 + MIN, _item("red")))
    statushistory.record_board(conn, _board(T0 + 2 * MIN, _item("red")))
    statushistory.record_board(conn, _board(T0 + 3 * MIN, _item("green")))
    middle = _find(conn, T0 + 2 * MIN)
    assert [o.state for o in middle.opening] == ["red"] and len(middle.changes) == 1
    assert not _find(conn, T0 + 4 * MIN).opening
    assert not _find(conn, T0).opening  # green at the start


def test_gaps_are_disclosed(conn: sqlite3.Connection) -> None:
    statushistory.record_board(conn, _board(T0, _item("green")))
    statushistory.record_board(conn, _board(T0 + 60 * MIN, _item("green")))
    found = _find(conn, T0 + 10 * MIN, T0 + 20 * MIN)
    assert found.gaps == [(T0, T0 + 60 * MIN)] and not found.changes
    text = statushistory.render(found, since_us=T0 + 10 * MIN, until_us=T0 + 20 * MIN)
    assert "was not running" in text


def test_absent_items_and_placeholder_tiles(conn: sqlite3.Connection) -> None:
    other = _item("green", key="other-gw")
    statushistory.record_board(conn, _board(T0, _item("red"), other))
    statushistory.record_board(conn, _board(T0 + MIN))  # a tile with no items knows nothing
    assert not _find(conn).changes
    statushistory.record_board(conn, _board(T0 + 2 * MIN, other))
    assert [c.new for c in _find(conn).changes] == ["absent"]


def test_an_unreadable_router_is_not_a_recovery(conn: sqlite3.Connection) -> None:
    def cycle(minute: int, *items: Item) -> None:
        statushistory.record_board(conn, _board(T0 + minute * MIN, *items, signal="netwatch"))

    link, far = _item("red", key="hub-gw|192.0.2.1"), _item("green", key="far-gw|192.0.2.1")
    cycle(0, _item("green", key="hub-gw|192.0.2.1"), far)
    cycle(1, link, far)
    cycle(2, _item("stale", key="hub-gw"), far)
    cycle(3, link, far)
    assert [(c.item, c.old, c.new) for c in _find(conn).changes] == [
        ("hub-gw|192.0.2.1", "green", "red"),
        ("hub-gw", None, "stale"),
        ("hub-gw", "stale", "green"),
    ]


def test_a_router_that_stays_readable_is_recorded_once(conn: sqlite3.Connection) -> None:
    def cycle(minute: int, *items: Item) -> int:
        board = _board(T0 + minute * MIN, *items, signal="netwatch")
        return statushistory.record_board(conn, board)

    link, unread = _item("green", key="hub-gw|192.0.2.1"), _item("stale", key="hub-gw")
    cycle(0, link)
    assert [cycle(1, unread), cycle(2, link)] == [1, 1]
    assert [cycle(minute, link) for minute in range(3, 10)] == [0] * 7
    assert cycle(10, unread) == 1
    last = _find(conn).changes[-1]
    assert (last.old, last.new, last.held_s) == ("green", "stale", 8 * 60)


def test_search_filters_and_bounds(conn: sqlite3.Connection) -> None:
    statushistory.record_board(
        conn, _board(T0, _item("green"), _item("green", key="a_b"), _item("green", key="axb"))
    )
    for minute in range(1, 21):
        state = "red" if minute % 2 else "green"
        statushistory.record_board(
            conn, _board(T0 + minute * MIN, _item(state), _item(state, key="a_b"),
                         _item("green", key="axb")),
        )  # fmt: skip
    assert {c.item for c in _find(conn, item="RELAY").changes} == {"relay-gw"}
    assert {c.item for c in _find(conn, item="a_b").changes} == {"a_b"}
    assert not _find(conn, signal="netwatch").changes
    few = _find(conn, limit=5)
    assert len(few.changes) == 5 and few.omitted == 35
    assert few.changes[-1].at_us == T0 + 20 * MIN  # the newest are the ones kept


def test_cycle_records_and_a_broken_store_costs_nothing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert config.dash is not None
    state_dir = config.dash.state_dir

    def cycle(minute: int, up: bool) -> Board:
        return dash.run_cycle(
            config, now_us=NOW_US + minute * MIN, probe=lambda _host: (up, None),
            driver=_FakeDriver(),
        )  # fmt: skip

    cycle(0, True)
    for minute in range(1, 6):
        cycle(minute, False)
    conn = statushistory.connect_readonly(state_dir / statushistory.HISTORY_FILE)
    down = [c for c in _find(conn, NOW_US, NOW_US + 99 * MIN, signal="fleet").changes]
    conn.close()
    assert {(c.item, c.new) for c in down} == {("tamarack-internet-gw", "red"),
                                               ("basswood-gw", "red")}  # fmt: skip

    path = state_dir / statushistory.HISTORY_FILE
    for extra in ("", "-wal", "-shm"):
        path.with_name(path.name + extra).unlink(missing_ok=True)
    path.write_text("not a database, but long enough to be read as one " * 50)
    board = cycle(6, False)
    assert dash.load_board(state_dir) == board
    assert any("status history" in note for note in cycle(7, False).notes)


def test_lag_is_noted_on_the_board(tmp_path: Path) -> None:
    conn = statushistory.connect(tmp_path / statushistory.HISTORY_FILE)
    statushistory.record_board(conn, _board(T0, _item("green")))
    conn.close()
    notes: list[str] = []
    dash.write_board(tmp_path, _board(T0 + MIN, _item("green")))
    dash._note_history_lag(tmp_path, notes)
    assert not notes
    dash.write_board(tmp_path, _board(T0 + 30 * MIN, _item("green")))
    dash._note_history_lag(tmp_path, notes)
    assert "not being recorded" in notes[0]


def test_tool_and_cli(tmp_path: Path) -> None:
    now = int(datetime.now(UTC).timestamp()) * 1_000_000
    conn = statushistory.connect(tmp_path / "dash" / statushistory.HISTORY_FILE)
    statushistory.record_board(conn, _board(now - 5 * MIN, _item("green")))
    statushistory.record_board(conn, _board(now - 3 * MIN, _item("red")))
    conn.close()
    config = chat_config(tmp_path)
    config.dash = DashSettings(state_dir=tmp_path / "dash")
    ctx = ToolContext(config=config, driver=None, audit=AuditTrail(tmp_path / "audit.jsonl"))
    assert "relay-gw: green → red after 2m" in _status_history(ctx, {"item": "relay"})
    assert "No changes" in _status_history(ctx, {"item": "nothing-like-it"})
    assert "Could not read since" in _status_history(ctx, {"since": "lately"})
    assert "empty" in _status_history(ctx, {"since": "1h", "until": "2h"})

    path = _config(tmp_path).dash
    assert path is not None
    result = CliRunner().invoke(
        app, ["dash", "history", "relay", "--scope", str(tmp_path / "config.toml")]
    )
    assert result.exit_code == 0 and "green → red" in result.output


def test_who_can_search_it() -> None:
    assert "status_history" in {t.name for t in build_chat_tools()}
    assert "status_history" in {t.name for t in build_watch_tools()}
    assert "status_history" not in BUDGETED_LIVE_TOOL_NAMES
    for tier in ("operator", "safe"):
        assert "status_history" not in {t.name for t in build_radio_tools(tier)}


def test_what_happened_draws_on_every_source() -> None:
    prompt = build_system_prompt()
    section = prompt[prompt.index('"what happened to X') :][:2200]
    for source in ("status_history", "dash_status", "logs_query", "source='uisp'",
                   "metrics_history", "config_query", "weather_forecast"):  # fmt: skip
        assert source in section, source
    assert "status_history" in watch_system_prompt()


def test_obis_own_polling_is_named_from_config(tmp_path: Path) -> None:
    assert "as 'obi', through the API" in build_system_prompt(_config(tmp_path))
    assert "obi's own polling" not in build_system_prompt()


def test_a_season_is_searched_quickly(conn: sqlite3.Connection) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [
        (int((start + timedelta(minutes=3 * i)).timestamp() * 1e6), "fleet", f"d{i % 150}",
         f"d{i % 150}", "green", "red", "", None)
        for i in range(120_000)
    ]  # fmt: skip
    conn.executemany(
        "INSERT INTO changes (at_us, signal, item, label, old, new, detail, maintenance) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows,
    )  # fmt: skip
    began = datetime.now(UTC)
    found = _find(conn, rows[0][0], rows[-1][0] + 1, item="d7")  # type: ignore[arg-type]
    assert found.changes and (datetime.now(UTC) - began).total_seconds() < 2
