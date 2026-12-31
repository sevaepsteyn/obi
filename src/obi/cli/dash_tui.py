"""``obi dash tui`` — the DASH web widget, full-screen in a terminal (feature 140).

Pure presentation over the persisted ``board.json``: nothing here collects or judges. With the
incident service on, open and unseen incidents stand above the board (feature 164), and new ones
ring the terminal's bell; marking them as seen is the only thing written.
The view rules are ports of ``web/static/widgets/dash.js`` (same ordering, caps, staleness and
maintenance grouping), so the two surfaces never disagree about one board. A frame is a list of
Rich ``Text`` lines built by plain functions; only :func:`run` touches the terminal.
"""

from __future__ import annotations

import os
import re
import select
import signal
import sqlite3
import sys
import termios
import time
import tty
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, tzinfo
from itertools import zip_longest
from pathlib import Path
from types import FrameType

from rich.cells import cell_len, set_cell_size
from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

from obi.core.dash import STATES, Board, Item, Tile, load_board
from obi.core.incidents.inbox import Desk, Entry, Inbox
from obi.core.incidents.render import when

STALE_S = 180  # 3x the cycle cadence — dash.js STALE_MS
COLLAPSED_ITEMS = 3
MAINT_NAMES_SHOWN = 4
MIN_TILE_WIDTH = 44
TICK_S = 0.5
INCIDENTS_S = 5  # how often the incidents are read
INCIDENTS_SHOWN = 4
BELL = "\a"

NO_BOARD = "no dashboard snapshot yet — run: obi dash run (cron)"
STALE_BANNER = "board is stale — the dash cron is not writing; check: obi web status / obi dash run"
KEY_HELP = "arrows · enter/click expand · a all · wheel/pgdn scroll · q quit"
INCIDENT_HELP = "i incidents · s seen · "
WHEEL_LINES = 3
# Button events (1000) in the SGR encoding (1006), which has no 223-column limit.
MOUSE_ON, MOUSE_OFF = "\x1b[?1000h\x1b[?1006h", "\x1b[?1006l\x1b[?1000l"

# Shape as well as color, so a state reads without color.
_DOTS = {"green": "●", "stale": "○", "yellow": "▲", "red": "✖", "maint": "◌"}
# "stale" means obi cannot see, so it gets an alert color of its own, never a gray. Quiet text is
# "dim" (a fainter foreground), not "bright_black", which some themes map to the background.
_STYLES = {
    "green": "green",
    "stale": "bold magenta",
    "yellow": "bold yellow",
    "red": "bold red",
    "maint": "dim",
}
_QUIET = "dim"


def _style(state: str) -> str:
    return _STYLES.get(state, _STYLES["stale"])  # an unknown state is not a healthy one


# --- view rules (dash.js twins) ----------------------------------------------------------------


def is_stale(board: Board, now_us: int) -> bool:
    return now_us - board.generated_at_us > STALE_S * 1_000_000


def badge_text(board: Board, now_us: int, *, degraded: bool = False) -> str:
    # floor(x + 0.5) is JavaScript's Math.round; Python's round() is half-to-even.
    age_min = max(0, int((now_us - board.generated_at_us) / 60_000_000 + 0.5))
    if age_min < 1:
        age = "<1m"
    elif age_min < 120:
        age = f"{age_min}m"
    else:
        age = f"{int(age_min / 60 + 0.5)}h"
    text = f"stale ({age} old)" if is_stale(board, now_us) else f"{board.state} · {age}"
    return f"{text} · refresh failing" if degraded else text


def tile_state(tile: Tile, stale: bool) -> str:
    if stale:
        return "stale"
    return "maint" if tile.maintenance is not None else tile.state


def partition_items(items: list[Item]) -> tuple[list[Item], list[Item], list[Item]]:
    """Split into (problems, maintenance, ok), each worst first and then by label."""

    rank = {state: index for index, state in enumerate(STATES)}
    ordered = sorted(items, key=lambda i: (-rank.get(i.state, 0), i.label.casefold(), i.label))
    problems = [i for i in ordered if i.maintenance is None and i.state != "green"]
    maint = [i for i in ordered if i.maintenance is not None]
    ok = [i for i in ordered if i.maintenance is None and i.state == "green"]
    return problems, maint, ok


def collapsed_items(problems: list[Item], maint: list[Item], ok: list[Item]) -> list[Item]:
    """The first problems or, for a small all-healthy tile, its items: numbers matter there too."""

    if not problems and not maint and len(ok) <= COLLAPSED_ITEMS:
        return ok
    return problems[:COLLAPSED_ITEMS]


# --- state and keys ----------------------------------------------------------------------------


@dataclass
class View:
    """What the operator has done to the screen; the board itself is never modified."""

    selected: int = 0
    expanded: set[str] = field(default_factory=set)
    scroll: int = 0
    incidents: bool = False  # the full incident list instead of the board
    reveal: bool = False  # bring the selected tile into view on the next frame
    # Where the last frame drew each tile, for clicks: (top, bottom, left, right) in board
    # lines and columns, ends exclusive.
    boxes: list[tuple[int, int, int, int]] = field(default_factory=list)


def column_count(width: int) -> int:
    return max(1, width // MIN_TILE_WIDTH)


def handle_key(view: View, key: str, board: Board | None, width: int, page: int) -> bool:
    """Apply one key to ``view``; ``False`` means quit."""

    if key == "q":
        return False
    signals = [tile.signal for tile in board.tiles] if board is not None else []
    scrolls = {
        "pgdn": page,
        "pgup": -page,
        "J": 1,
        "K": -1,
        "wheeldown": WHEEL_LINES,
        "wheelup": -WHEEL_LINES,
        "home": -view.scroll,
        "end": 1_000_000,  # clamped by frame()
    }
    moves = {"left": -1, "right": 1, "up": -column_count(width), "down": column_count(width)}
    if key == "i":
        view.incidents, view.scroll = not view.incidents, 0
    elif view.incidents and key in ("up", "down"):
        view.scroll = max(0, view.scroll + (1 if key == "down" else -1))
    elif view.incidents and key not in scrolls:
        return True  # the board's own keys: it is not on the screen
    elif key in scrolls:
        view.scroll = max(0, view.scroll + scrolls[key])
    elif not signals:
        return True
    elif key in moves:
        target = view.selected + moves[key]
        if 0 <= target < len(signals):
            view.selected = target
        elif key == "down":  # a short last row: land on its last tile
            view.selected = len(signals) - 1
        view.reveal = True
    elif key == "toggle":
        view.expanded ^= {signals[min(view.selected, len(signals) - 1)]}
        view.reveal = True
    elif key == "a":
        view.expanded = set() if view.expanded >= set(signals) else set(signals)
        view.reveal = True
    return True


def handle_click(view: View, column: int, row: int, board: Board | None, room: int) -> None:
    """A click (0-based screen cell) selects the tile under it and expands or collapses it."""

    if (
        board is None or view.incidents or not 1 <= row <= room
    ):  # the header and footer are not the board
        return
    line = row - 1 + view.scroll
    for index, (top, bottom, left, right) in enumerate(view.boxes[: len(board.tiles)]):
        if top <= line < bottom and left <= column < right:
            view.selected = index
            view.expanded ^= {board.tiles[index].signal}
            # Expanding leaves the tile under the pointer, so a second click undoes the first.
            # Collapsing a tile scrolled past its top would otherwise lose it.
            view.reveal = top < view.scroll
            return


_ESCAPES = {
    "A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end",
    "1~": "home", "4~": "end", "5~": "pgup", "6~": "pgdn", "7~": "home", "8~": "end",
}  # fmt: skip
_PLAIN = {
    "\r": "toggle", "\n": "toggle", " ": "toggle",
    "h": "left", "j": "down", "k": "up", "l": "right",
    "g": "home", "G": "end", "f": "pgdn", "b": "pgup",
}  # fmt: skip
_ESCAPE_RE = re.compile(r"\x1b(?:\[(<?[0-9;]*[@-~])|O([@-~]))")
_PARTIAL_RE = re.compile(r"\x1b(?:\[<?[0-9;]*|O)?\Z")
_MOUSE_RE = re.compile(r"<(\d+);(\d+);(\d+)M")  # a trailing "m" is a release


def _decode_mouse(sequence: str) -> str | None:
    """``wheelup``, ``wheeldown`` or ``click:<column>:<row>`` (0-based); others are ignored."""

    if not (match := _MOUSE_RE.fullmatch(sequence)):
        return None
    button, column, row = (int(group) for group in match.groups())
    button &= ~0b11100  # shift, meta and control held
    if button == 0:
        return f"click:{column - 1}:{row - 1}"
    return {64: "wheelup", 65: "wheeldown"}.get(button)


def decode_keys(buffer: str) -> tuple[list[str], str]:
    """Decode terminal input into key names, plus an unfinished escape sequence to keep."""

    keys: list[str] = []
    pos = 0
    while pos < len(buffer):
        if buffer[pos] != "\x1b":
            keys.append(_PLAIN.get(buffer[pos], buffer[pos]))
            pos += 1
        elif match := _ESCAPE_RE.match(buffer, pos):
            sequence = match[1] or match[2]
            if name := _ESCAPES.get(sequence) or _decode_mouse(sequence):
                keys.append(name)
            pos = match.end()
        elif _PARTIAL_RE.match(buffer, pos):
            return keys, buffer[pos:]
        else:
            pos += 1  # a lone ESC in front of something else
    return keys, ""


# --- rendering ---------------------------------------------------------------------------------


def _clean(text: str) -> str:
    """Board text comes from devices: no control character may reach the terminal."""

    return "".join(ch if ch.isprintable() else " " for ch in text)


def _fit(text: str, width: int) -> str:
    """Exactly ``width`` cells, with an ellipsis when cut."""

    if width <= 0:
        return ""
    if cell_len(text) > width:
        return set_cell_size(text, width - 1) + "…"
    return set_cell_size(text, width)


def _wrap(text: str, width: int) -> list[str]:
    lines = Text(text).wrap(Console(width=max(1, width)), max(1, width))
    return [line.plain.rstrip() for line in lines] or [""]


def _tile_body(tile: Tile, stale: bool, is_open: bool, width: int) -> list[Text]:
    problems, maint, ok = partition_items(tile.items)
    rows: list[Text] = []
    shown = [*problems, *maint, *ok] if is_open else collapsed_items(problems, maint, ok)
    for item in shown:
        state = "stale" if stale else "maint" if item.maintenance is not None else item.state
        label, detail = _clean(item.label), _clean(item.detail)
        full = f"{label}  {detail}" if detail else label
        # Expanded is where a long detail can be read in full, so it wraps there.
        texts = _wrap(full, width - 2) if is_open else [_fit(full, width - 2)]
        for index, text in enumerate(texts):
            # append(), not Text(..., style): a Text's own style would tint the whole line.
            row = Text().append(f"{_DOTS.get(state, '?')} " if index == 0 else "  ", _style(state))
            row.append(_fit(text, width - 2), _QUIET if state == "maint" else "")
            # A problem's reason is the message, so it stays at full strength; only the
            # details of healthy items recede.
            label_end = 2 + len(label) if index == 0 else 2
            if state == "green":
                row.stylize("dim", label_end)
            elif state != "maint":
                row.stylize("bold", 2, label_end)
            rows.append(row)
    if not is_open and maint:
        names = ", ".join(_clean(item.label) for item in maint[:MAINT_NAMES_SHOWN])
        extra = len(maint) - MAINT_NAMES_SHOWN
        text = f"  maintenance ({len(maint)}): {names}" + (f" +{extra}" if extra > 0 else "")
        rows.append(Text(_fit(text, width), _QUIET))
    if not is_open and len(problems) > COLLAPSED_ITEMS:
        more = f"  +{len(problems) - COLLAPSED_ITEMS} more"
        rows.append(Text(_fit(more, width), _QUIET))
    return rows


def _tile_box(body: list[Text], tile: Tile, stale: bool, selected: bool, width: int) -> list[Text]:
    state = tile_state(tile, stale)
    _, maint, ok = partition_items(tile.items)
    tl, tr, bl, br, h, v = "┏┓┗┛━┃" if selected else "┌┐└┘─│"
    border = _QUIET if state in ("green", "maint") else _style(state)
    if selected and border == _QUIET:
        border = "bold"
    inner = max(0, width - 4)

    count = f" {len(ok)}/{len(tile.items) - len(maint)} "
    name = _fit(_clean(tile.signal).upper(), min(cell_len(tile.signal), inner))
    head = Text().append(f"{tl}{h} ", border).append(name, "bold").append(" ")
    head.append(f"{_DOTS.get(state, '?')} {state} ", _style(state))
    head.append(h * max(0, width - head.cell_len - len(count) - 2), border)
    head.append(count, _QUIET).append(f"{h}{tr}", border)

    lines = [head]
    for row in body:
        line = Text().append(f"{v} ", border).append_text(row)
        lines.append(line.append(" " * (inner - row.cell_len)).append(f" {v}", border))
    lines.append(Text(f"{bl}{h * max(0, width - 2)}{br}", border))
    return lines


def _incident_line(entry: Entry, width: int) -> Text:
    state = "green" if not entry.down else "red" if entry.severity == "outage" else "yellow"
    line = Text().append(f"{_DOTS[state]} ", _style(state))
    if entry.new:
        line.append("NEW ", "bold")
    text = " · ".join([entry.headline, *entry.details])
    return line.append(_fit(_clean(text), max(0, width - line.cell_len)))


def _incident_strip(inbox: Inbox | None, width: int) -> list[Text]:
    """Above the board: what is down or not seen yet, unseen first."""

    if inbox is None:
        return []
    lines = [Text(t, _style("stale")) for t in _wrap(_clean(inbox.warning or ""), width) if t]
    listed = sorted((e for e in inbox.entries if e.down or e.new), key=lambda e: not e.new)
    lines += [_incident_line(entry, width) for entry in listed[:INCIDENTS_SHOWN]]
    if len(listed) > INCIDENTS_SHOWN:
        lines.append(Text(f"  +{len(listed) - INCIDENTS_SHOWN} more incidents: press i", _QUIET))
    return lines


def _incident_list(inbox: Inbox | None, tz: tzinfo, width: int) -> list[Text]:
    if inbox is None:
        return [Text("no incidents recorded: obi incidents start", "yellow")]
    lines = [Text(t, _style("stale")) for t in _wrap(_clean(inbox.warning or ""), width) if t]
    for entry in inbox.entries:
        lines.append(_incident_line(entry, width))
        for item in entry.news:
            text = f"    {when(item.at_us, tz)}  {_clean(item.text)}"
            lines += [Text(t, "bold" if item.new else _QUIET) for t in _wrap(text, width)]
    return lines or [Text("no incidents in the last 30 days", "green")]


def _board_lines(
    board: Board, view: View, now_us: int, width: int, above: list[Text]
) -> tuple[list[Text], int, int]:
    """Every line of the board, plus the selected tile's (first, last + 1) line span."""

    stale = is_stale(board, now_us)
    lines = list(above)
    if stale:
        lines += [Text(line, _style("stale")) for line in _wrap(STALE_BANNER, width)]
    if board.maintenance is not None:
        text = f"MAINT: {_clean(board.maintenance.line())}"
        lines += [Text(line, _QUIET) for line in _wrap(text, width)]

    columns = column_count(width)
    tile_width = (width - (columns - 1)) // columns
    top = bottom = 0
    view.boxes = []
    for start in range(0, len(board.tiles), columns):
        row = list(enumerate(board.tiles))[start : start + columns]
        bodies = [
            _tile_body(tile, stale, tile.signal in view.expanded, tile_width - 4) for _, tile in row
        ]
        # Collapsed tiles share a height so the row looks even; an expanded one grows alone.
        is_open = [tile.signal in view.expanded for _, tile in row]
        even = max((len(b) for b, o in zip(bodies, is_open, strict=True) if not o), default=0)
        boxes = []
        for column, ((index, tile), body) in enumerate(zip(row, bodies, strict=True)):
            padding = 0 if is_open[column] else even - len(body)
            box = _tile_box(
                body + [Text("")] * padding, tile, stale, index == view.selected, tile_width
            )
            left = column * (tile_width + 1)
            view.boxes.append((len(lines), len(lines) + len(box), left, left + tile_width))
            if index == view.selected:
                top, bottom = len(lines), len(lines) + len(box)
            boxes.append(box)
        blank = Text(" " * tile_width)
        lines += [Text(" ").join(parts) for parts in zip_longest(*boxes, fillvalue=blank)]
    for note in board.notes:
        lines += [Text(line, _QUIET) for line in _wrap(f"note: {_clean(note)}", width)]
    return lines, top, bottom


def frame(
    board: Board | None,
    view: View,
    now_us: int,
    width: int,
    height: int,
    *,
    degraded: bool = False,
    inbox: Inbox | None = None,
    tz: tzinfo = UTC,
) -> list[Text]:
    """One full screen: header, the visible slice of the board, footer. Clamps ``view``."""

    header = Text().append("obi dash  ", "bold")
    above = _incident_strip(inbox, width)
    if board is None:
        lines, top, bottom = [*above, Text(NO_BOARD, "yellow")], 0, 0
    else:
        view.selected = min(view.selected, max(0, len(board.tiles) - 1))
        state = "stale" if is_stale(board, now_us) else board.state
        badge = _clean(badge_text(board, now_us))
        header.append(f"{_DOTS.get(state, '?')} {badge}", _style(state))
        if degraded:  # its own color: a green board must not vouch for a failing refresh
            header.append(" · refresh failing", _STYLES["yellow"])
        lines, top, bottom = _board_lines(board, view, now_us, width, above)
    if view.incidents:
        lines, top, bottom = _incident_list(inbox, tz, width), 0, 0

    room = max(1, height - 2)
    if view.reveal:
        view.reveal = False
        if bottom > view.scroll + room:
            view.scroll = bottom - room
        view.scroll = min(view.scroll, top)  # a tile taller than the screen shows its top
    view.scroll = max(0, min(view.scroll, len(lines) - room))
    visible = lines[view.scroll : view.scroll + room]
    visible += [Text("")] * (room - len(visible))

    footer = KEY_HELP if inbox is None else INCIDENT_HELP + KEY_HELP
    if len(lines) > room:
        footer = f"{view.scroll + 1}-{view.scroll + room}/{len(lines)} · {footer}"
    screen = [header, *visible, Text(footer, _QUIET)][: max(1, height)]
    for line in screen:
        line.no_wrap = True
        line.truncate(width, overflow="ellipsis")
    return screen


# --- terminal ----------------------------------------------------------------------------------


def _read_board(state_dir: Path) -> Board | None:
    try:
        return load_board(state_dir)
    except (ValueError, TypeError, KeyError, AttributeError):  # valid JSON, wrong shape
        return None


def _read_inbox(desk: Desk, now_us: int) -> Inbox | None:
    try:
        return desk.read(now_us)
    except sqlite3.Error as exc:
        return Inbox(warning=f"The incidents cannot be read: {exc}")


def _mark_seen(desk: Desk, inbox: Inbox, now_us: int) -> Inbox | None:
    """Mark what is on the screen; news that arrived since stays new."""

    try:
        desk.mark({e.id: e.last for e in inbox.entries if e.new}, now_us)
    except sqlite3.Error as exc:
        return replace(inbox, warning=f"Not marked as seen: {exc}")
    return _read_inbox(desk, now_us)


@contextmanager
def _mouse(console: Console) -> Iterator[None]:
    """Have the terminal report clicks and the wheel; without support this does nothing."""

    def send(sequence: str) -> None:
        console.file.write(sequence)
        console.file.flush()

    send(MOUSE_ON)
    try:
        yield
    finally:
        send(MOUSE_OFF)


@contextmanager
def _key_input(fd: int) -> Iterator[None]:
    """Unbuffered, unechoed input; SIGTERM/SIGHUP unwind normally so the screen is restored."""

    def leave(signum: int, _frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    saved = termios.tcgetattr(fd)
    handlers = {sig: signal.signal(sig, leave) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        tty.setcbreak(fd)
        # Suspending would strand the shell in the alternate screen.
        attrs = termios.tcgetattr(fd)
        attrs[6][termios.VSUSP] = bytes([os.fpathconf(fd, "PC_VDISABLE") & 0xFF])
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)  # unread mouse reports die here
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def run(
    state_dir: Path,
    console: Console,
    *,
    clock: Callable[[], float] = time.time,
    desk: Desk | None = None,
) -> None:
    """Show the board until the operator quits. Needs a real terminal on stdin and stdout."""

    fd = sys.stdin.fileno()
    view = View()
    board: Board | None = None
    pending = ""
    shown: list[Text] | None = None
    inbox: Inbox | None = None
    read_at: float | None = None
    known: int | None = None  # the newest news already on the screen
    with (
        _key_input(fd),
        Live(console=console, screen=True, auto_refresh=False) as live,
        _mouse(console),
    ):
        try:
            while True:
                latest = _read_board(state_dir)
                board = latest or board  # keep the last good board through a failed read
                now = clock()
                if desk is not None and (read_at is None or not 0 <= now - read_at < INCIDENTS_S):
                    inbox, read_at = _read_inbox(desk, int(now * 1e6)), now
                    if inbox is not None:
                        if known is not None and inbox.arrived(known):
                            console.file.write(BELL)
                            console.file.flush()
                        known = max(known or 0, inbox.newest)
                    elif known is None:
                        known = 0  # nothing recorded yet, so whatever comes first is news
                width, height = console.size
                lines = frame(
                    board,
                    view,
                    int(now * 1_000_000),
                    width,
                    height,
                    degraded=latest is None,
                    inbox=inbox,
                    tz=desk.tz if desk is not None else UTC,
                )
                if lines != shown or [t.spans for t in lines] != [t.spans for t in shown or []]:
                    live.update(Group(*lines), refresh=True)
                    shown = lines
                if not select.select([fd], [], [], TICK_S)[0]:
                    pending = ""  # nothing followed: it was a bare Esc, not a split sequence
                    continue
                data = os.read(fd, 1024)
                if not data:  # the terminal went away
                    return
                keys, pending = decode_keys(pending + data.decode("utf-8", "ignore"))
                for key in keys:
                    if key.startswith("click:"):
                        column, row = key.split(":")[1:]
                        handle_click(view, int(column), int(row), board, max(1, height - 2))
                    elif key == "s" and desk is not None and inbox is not None:
                        inbox = _mark_seen(desk, inbox, int(clock() * 1e6))
                    elif not handle_key(view, key, board, width, max(1, height - 3)):
                        return
        except KeyboardInterrupt:
            return
