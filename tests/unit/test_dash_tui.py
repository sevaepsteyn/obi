"""Unit (feature 140): `obi dash tui` — widget parity, frames, keys, and a real pty session."""

from __future__ import annotations

import dataclasses
import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest
from rich.console import Console
from rich.style import Style
from typer.testing import CliRunner

from obi.cli import dash_tui as tui
from obi.cli.main import app
from obi.core import dash
from obi.core.maintenance import MaintenanceSummary
from obi.web.server import STATIC_DIR

NOW_US = 1_787_000_000_000_000


def _item(label: str, state: str = "green", detail: str = "up", maint: str | None = None):  # noqa: ANN202
    return dash.Item(key=label, label=label, state=state, detail=detail, maintenance=maint)


def _board(*, age_s: float = 10, now_us: int = NOW_US) -> dash.Board:
    fleet = [
        _item("oak-gw"),
        _item("aspen-ap", "yellow", "loss 6%"),
        _item("aspen-gw", "red", "down 14m"),
        _item("Birch-gw", "red", "down 2h"),
        _item("birch-ptp-oak-60", "stale", "no data"),
        _item("cedar-gw", "red", "down 33d", "config"),
        _item("dogwood-gw", "green", "up", "uisp"),
    ]
    tiles = [
        dash.Tile("fleet", "red", fleet, 60),
        dash.Tile("ping", "green", [_item("google", detail="rtt 22 ms")], 60),
        dash.Tile(
            "mesh", "yellow", [_item("radio", "yellow", "gone", "config")], 300, None, "config"
        ),
    ]
    return dash.Board(
        generated_at_us=now_us - round(age_s * 1_000_000),
        state="red",
        tiles=tiles,
        notes=["uisp snapshot absent"],
        maintenance=MaintenanceSummary(sites=["cedar"], signals=["mesh"], reason="teardown"),
    )


def _screen(board: dash.Board | None, view: tui.View | None = None, *, width: int = 100,
            height: int = 40, degraded: bool = False) -> list[str]:  # fmt: skip
    lines = tui.frame(board, view or tui.View(), NOW_US, width, height, degraded=degraded)
    assert len(lines) == height
    assert all(line.cell_len <= width for line in lines)
    return [line.plain for line in lines]


# --- parity with the widget --------------------------------------------------------------------

_PARITY_JS = """
const mod = await import(process.argv[1]);
const { boards, now } = JSON.parse(process.argv[2]);
const labels = (items) => items.map((i) => i.label);
console.log(JSON.stringify(boards.map((b) => ({
  badge: mod.badgeText(b, now),
  degraded: mod.badgeText(b, now, { degraded: true }),
  maint: mod.maintenanceLine(b.maintenance),
  tiles: b.tiles.map((t) => {
    const p = mod.partitionItems(t.items);
    const state = mod.tileState(t, mod.isStale(b, now));
    return [state, ...[p.problems, p.maint, p.ok, mod.collapsedItems(p)].map(labels)];
  }),
}))));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_view_rules_match_the_web_widget() -> None:
    # Ages straddle every branch: <1m, half-minute rounding, the 180 s limit, minutes to hours.
    boards = [_board(age_s=s) for s in (0, 29, 30, 90, 150, 180, 181, 7169, 7170, 9000, 400_000)]
    crowded = _board()
    crowded.tiles[1].items.extend(_item(f"ref-{n}") for n in range(3))
    boards.append(crowded)
    payload = json.dumps({"boards": [b.to_json() for b in boards], "now": NOW_US / 1000})
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", _PARITY_JS,
         str(STATIC_DIR / "widgets" / "dash.js"), payload],
        capture_output=True, text=True, timeout=30, check=True,
    )  # fmt: skip
    ours = [
        {
            "badge": tui.badge_text(b, NOW_US),
            "degraded": tui.badge_text(b, NOW_US, degraded=True),
            "maint": b.maintenance.line() if b.maintenance else None,
            "tiles": [
                [tui.tile_state(t, tui.is_stale(b, NOW_US)),
                 *([i.label for i in group] for group in tui.partition_items(t.items)),
                 [i.label for i in tui.collapsed_items(*tui.partition_items(t.items))]]
                for t in b.tiles
            ],
        }
        for b in boards
    ]  # fmt: skip
    assert ours == json.loads(proc.stdout)


# --- frames ------------------------------------------------------------------------------------


def test_collapsed_board() -> None:
    text = "\n".join(_screen(_board()))
    assert "✖ red · <1m" in text
    assert "MAINT: sites cedar; signals mesh — teardown" in text
    assert "FLEET ✖ red" in text and "1/5" in text  # 5 = 7 items minus 2 in maintenance
    assert "MESH ◌ maint" in text and "0/0" in text
    assert "aspen-gw  down 14m" in text
    assert "+1 more" in text and "birch-ptp-oak-60" not in text  # 4 problems, 3 shown
    assert "maintenance (2): cedar-gw, dogwood-gw" in text
    assert "google  rtt 22 ms" in text  # a small healthy tile shows its numbers
    assert "oak-gw  up" not in text  # healthy items never crowd a tile that has problems
    assert "note: uisp snapshot absent" in text


@pytest.mark.parametrize(("healthy", "maint", "listed"), [(3, 0, 3), (4, 0, 0), (2, 1, 0)])
def test_only_small_fully_healthy_tiles_list_their_items(
    healthy: int, maint: int, listed: int
) -> None:
    items = [_item(f"up-{n}") for n in range(healthy)]
    items += [_item(f"off-{n}", maint="config") for n in range(maint)]
    board = dataclasses.replace(_board(), tiles=[dash.Tile("ping", "green", items, 60)])
    text = "\n".join(_screen(board))
    assert text.count("● up-") == listed
    assert ("maintenance (1): off-0" in text) == bool(maint)


def test_expanded_tile_lists_everything_and_wraps_details() -> None:
    board = _board()
    board.tiles[0].items.append(_item("elm-gw", "red", "word " * 30 + "END"))
    view = tui.View()
    assert "END" not in "\n".join(_screen(board, view))
    tui.handle_key(view, "toggle", board, 100, 10)
    text = "\n".join(_screen(board, view))
    for label in ("oak-gw", "birch-ptp-oak-60", "cedar-gw", "dogwood-gw", "END"):
        assert label in text
    assert "more" not in text


def _box_heights(view: tui.View) -> list[int]:
    return [bottom - top for top, bottom, _, _ in view.boxes]


def test_expanding_a_tile_leaves_its_neighbor_alone() -> None:
    board, view = _board(), tui.View()
    before = _screen(board, view)
    fleet, ping, _ = _box_heights(view)
    assert fleet == ping  # collapsed: an even row
    view.expanded = {"ping"}
    _screen(board, view)
    assert _box_heights(view)[:2] == [fleet, 3]  # one item: only as tall as it needs
    view.expanded = {"fleet"}
    after = _screen(board, view)
    fleet, ping, _ = _box_heights(view)
    assert (fleet, ping) == (9, 3)  # all 7 items; its one item
    # The space under the short neighbor is empty, and clicking it does nothing.
    top, _, left, right = view.boxes[1]
    assert after[1 + top + ping][left:right].strip() == ""
    tui.handle_click(view, left + 2, 1 + top + ping, board, 38)
    assert view.expanded == {"fleet"} and len(before) == len(after)


def test_stale_board_shows_no_live_state() -> None:
    view = tui.View(expanded={"fleet", "ping", "mesh"})
    text = "\n".join(_screen(_board(age_s=600), view, height=60))
    assert "stale (10m old)" in text and "board is stale" in text
    assert not any(dot in text for dot in "●▲✖◌")


def test_absent_board_and_degraded_refresh() -> None:
    assert any("obi dash run" in line for line in _screen(None, degraded=True))
    assert "refresh failing" in _screen(_board(), degraded=True)[0]


def _style_of(lines: list, text: str) -> Style:  # noqa: ANN001
    line = next(line for line in lines if text in line.plain)
    return line.get_style_at_offset(Console(), line.plain.index(text))


def test_alerts_stand_out_and_only_quiet_text_recedes() -> None:
    lines = tui.frame(_board(), tui.View(expanded={"fleet", "ping"}), NOW_US, 60, 60)
    for reason, dot, color in (("down 14m", "✖ aspen-gw", "red"), ("loss 6%", "▲ aspen", "yellow"),
                               ("no data", "○ birch", "magenta")):  # fmt: skip
        assert not _style_of(lines, reason).dim  # why it is broken: full strength
        found = _style_of(lines, dot).color
        assert found is not None and found.name == color
    assert _style_of(lines, "rtt 22 ms").dim and _style_of(lines, "down 33d").dim
    # Planned work inside a red tile must not look red.
    assert _style_of(lines, "cedar-gw").color is None and _style_of(lines, "down 14m").color is None
    # bright_black is the background color in some themes: never use it.
    assert not any("bright_black" in str(s.style) for line in lines for s in line.spans)
    assert not any("bright_black" in str(line.style) for line in lines)


def test_a_failing_refresh_is_never_green() -> None:
    board = dataclasses.replace(_board(), state="green")
    header = tui.frame(board, tui.View(), NOW_US, 100, 40, degraded=True)
    assert _style_of(header, "green").color.name == "green"  # type: ignore[union-attr]
    assert _style_of(header, "refresh failing").color.name == "yellow"  # type: ignore[union-attr]


def test_control_characters_never_reach_the_screen() -> None:
    board = _board()
    board.tiles[1].items.append(_item("evil\x1b]0;x\x07", "red", "a\nb\x9b2J"))
    board.notes.append("n\x1b[2J")
    text = "".join(_screen(board, tui.View(expanded={"ping"})))
    assert "evil" in text and text.isprintable()


@pytest.mark.parametrize("width", [1, 5, 20, 43, 80, 88, 133, 250])
@pytest.mark.parametrize("height", [1, 2, 3, 24])
def test_any_window_size_renders(width: int, height: int) -> None:
    _screen(_board(), tui.View(expanded={"fleet"}, reveal=True), width=width, height=height)


def test_boxes_line_up_and_columns_follow_width() -> None:
    for width, columns in ((60, 1), (88, 2), (140, 3)):
        lines = _screen(_board(), width=width)
        heads = [line for line in lines if "┏" in line or "┌" in line]
        assert sum(line.count("┏") + line.count("┌") for line in heads) == 3
        assert heads[0].count("┐") + heads[0].count("┓") == columns


# --- keys --------------------------------------------------------------------------------------


def test_decode_keys_handles_split_sequences() -> None:
    assert tui.decode_keys("\x1b[Aj\x1bOB\x1b[6~ q") == (
        ["up", "down", "down", "pgdn", "toggle", "q"], "",
    )  # fmt: skip
    assert tui.decode_keys("k\x1b[") == (["up"], "\x1b[")
    assert tui.decode_keys("\x1b[" + "A") == (["up"], "")
    assert tui.decode_keys("\x1b[1;5C\x1b[200~") == ([], "")  # unbound: swallowed, not typed


def test_selection_stays_on_the_board() -> None:
    board, view = _board(), tui.View()
    for key, expected in (
        ("left", 0),
        ("up", 0),
        ("right", 1),
        ("down", 2),
        ("down", 2),
        ("up", 0),
    ):
        assert tui.handle_key(view, key, board, 88, 10)  # two columns, three tiles
        assert view.selected == expected
    tui.handle_key(view, "a", board, 88, 10)
    assert view.expanded == {"fleet", "ping", "mesh"}
    tui.handle_key(view, "a", board, 88, 10)
    assert view.expanded == set()
    assert tui.handle_key(view, "toggle", None, 88, 10)  # no board yet: harmless
    assert not tui.handle_key(view, "q", board, 88, 10)


def test_decode_mouse() -> None:
    assert tui.decode_keys("\x1b[<0;5;9M\x1b[<0;5;9m") == (["click:4:8"], "")  # press, release
    assert tui.decode_keys("\x1b[<64;1;1M\x1b[<65;300;1M") == (["wheelup", "wheeldown"], "")
    assert tui.decode_keys("\x1b[<4;2;2M") == (["click:1:1"], "")  # with shift
    assert tui.decode_keys("\x1b[<2;5;9M\x1b[<66;5;9M") == ([], "")  # right button, sideways
    assert tui.decode_keys("q\x1b[<0;5") == (["q"], "\x1b[<0;5")


@pytest.mark.parametrize("scroll", [0, 2])
def test_click_toggles_the_tile_under_the_pointer(scroll: int) -> None:
    board, view = _board(), tui.View(scroll=scroll)
    lines = _screen(board, view, width=100, height=12)
    assert view.scroll == scroll
    row = next(n for n, line in enumerate(lines) if "MESH" in line)
    column = lines[row].index("MESH")
    tui.handle_click(view, column, row, board, 10)
    assert view.selected == 2 and view.expanded == {"mesh"}
    again = _screen(board, view, width=100, height=12)
    assert "MESH" in again[row]  # still under the pointer
    tui.handle_click(view, column, row, board, 10)
    assert view.expanded == set()


def test_clicks_off_the_tiles_do_nothing() -> None:
    board, view = _board(), tui.View()
    lines = _screen(board, view, width=100, height=20)
    ping = next(line for line in lines if "PING" in line)
    gap = ping.index("┓") + 1  # the space between the two columns
    note = next(n for n, line in enumerate(lines) if "note:" in line)
    for column, row in ((0, 0), (gap, lines.index(ping)), (5, note), (5, 19), (500, 5)):
        tui.handle_click(view, column, row, board, 18)
    tui.handle_click(view, 3, 3, None, 18)
    assert view.expanded == set() and view.selected == 0


def test_wheel_scrolls_and_collapsing_a_scrolled_tile_keeps_it_in_view() -> None:
    board = _board()
    board.tiles[0].items.extend(_item(f"host-{n:03}") for n in range(60))
    view = tui.View(expanded={"fleet"})
    _screen(board, view, width=80, height=24)
    for _ in range(10):
        tui.handle_key(view, "wheeldown", board, 80, 21)
    assert "FLEET" not in "\n".join(_screen(board, view, width=80, height=24))
    assert view.scroll == 30
    tui.handle_click(view, 5, 10, board, 22)
    assert "FLEET" in "\n".join(_screen(board, view, width=80, height=24))


def test_every_item_is_reachable_at_80x24() -> None:
    board = _board()
    board.tiles[0].items.extend(_item(f"host-{n:03}") for n in range(120))
    view = tui.View(expanded={"fleet"})
    seen = ""
    for _ in range(20):
        seen += "\n".join(_screen(board, view, width=80, height=24))
        tui.handle_key(view, "pgdn", board, 80, 21)
    assert all(f"host-{n:03}" in seen for n in range(120))
    tui.handle_key(view, "end", board, 80, 21)
    assert "note: uisp" in "\n".join(_screen(board, view, width=80, height=24))
    view.selected = 2
    tui.handle_key(view, "up", board, 80, 21)  # selecting scrolls the tile into view
    assert "┏" in "\n".join(_screen(board, view, width=80, height=24))


# --- the command -------------------------------------------------------------------------------


def _config(tmp_path: Path) -> Path:
    config = tmp_path / "config.toml"
    config.write_text(
        f'[logs]\ndb_path = "{tmp_path / "logs.db"}"\n'
        f'\n[dash]\nenabled = true\nstate_dir = "{tmp_path / "dash"}"\n'
    )
    config.chmod(0o600)
    return config


def test_refuses_without_a_terminal(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["dash", "tui", "--scope", str(_config(tmp_path))])
    assert result.exit_code == 2
    assert "obi dash show" in result.output


# The child compares its own terminal settings: macOS revokes the pty when the session leader exits.
_CHILD = """
import sys, termios
from obi.cli.main import app
def settings():
    attrs = termios.tcgetattr(0)
    attrs[3] &= ~getattr(termios, "PENDIN", 0)  # a kernel status bit, not a setting
    return attrs
before = settings()
try:
    app()
finally:
    print("RESTORED" if settings() == before else "NOT-RESTORED", flush=True)
"""


class _Session:
    """`obi dash tui` on a real pseudo-terminal."""

    def __init__(self, config: Path) -> None:
        self.master, self.slave = pty.openpty()
        termios.tcsetwinsize(self.slave, (30, 100))
        self.output = ""
        env = {**os.environ, "TERM": "xterm-256color"}
        for name in ("COLUMNS", "LINES", "NO_COLOR"):
            env.pop(name, None)
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _CHILD, "dash", "tui", "--scope", str(config)],
            env=env, preexec_fn=self._as_from_a_terminal,
        )  # fmt: skip

    def _as_from_a_terminal(self) -> None:
        # A suite started with `&` inherits an ignored SIGINT, and so would the app.
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.login_tty(os.dup(self.slave))

    def wait_for(self, text: str) -> None:
        deadline = time.monotonic() + 20
        while text not in self.output:
            assert time.monotonic() < deadline, f"no {text!r} in {self.output[-2000:]!r}"
            if select.select([self.master], [], [], 0.2)[0]:
                self.output += os.read(self.master, 65536).decode("utf-8", "ignore")

    def finish(self) -> int:
        self.wait_for("\x1b[?1049l")  # left the alternate screen
        self.wait_for("RESTORED")
        assert tui.MOUSE_OFF in self.output
        assert "NOT-RESTORED" not in self.output
        return self.proc.wait(timeout=20)

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        os.close(self.master)
        os.close(self.slave)


@pytest.mark.parametrize("ending", ["q", "ctrl-c", "sigterm"])
def test_live_session_updates_and_restores_the_terminal(tmp_path: Path, ending: str) -> None:
    session = _Session(_config(tmp_path))
    try:
        session.wait_for("no dashboard snapshot yet")
        assert "\x1b[?1049h" in session.output
        now_us = int(time.time() * 1_000_000)
        dash.write_board(tmp_path / "dash", _board(now_us=now_us))
        session.wait_for("+1 more")  # picked up with no key press
        assert tui.MOUSE_ON in session.output
        os.write(session.master, b"\x1b[<0;5;4M\x1b[<0;5;4m")  # click the first tile
        session.wait_for("birch-ptp-oak-60")
        (tmp_path / "dash" / dash.BOARD_FILE).write_text('{"tiles": 3}')
        session.wait_for("refresh failing")
        if ending == "sigterm":
            session.proc.send_signal(signal.SIGTERM)
            assert session.finish() == 128 + signal.SIGTERM
        else:
            os.write(session.master, b"q" if ending == "q" else b"\x03")
            assert session.finish() == 0
    finally:
        session.close()
