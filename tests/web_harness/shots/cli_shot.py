"""Terminal pictures for the README and guides: real `obi` commands over the demo dataset.

Dev tooling only. These pictures are published, so nothing here can reach live data: commands run
on a throwaway copy of the sanitized dataset (`obi demo snapshot`), with every obi path pointed at
the copy, all network connections refused, and the clock set to the dataset's own time.

    python tests/web_harness/shots/cli_shot.py                 # every shot -> docs/images/
    python tests/web_harness/shots/cli_shot.py --only cli-logs --text   # print it, write nothing
    python tests/web_harness/shots/cli_shot.py --try "audit status"      # any other command
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.terminal_theme import TerminalTheme
from rich.text import Text

REPO = Path(__file__).resolve().parents[3]
CHROME = os.environ.get(
    "OBI_CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
)
PIXEL_WIDTH = 1400  # like the other docs/images
# The web workspace's palette (theme.css): black, red, green, yellow, blue, magenta, cyan, white.
_ANSI = [(27, 30, 38), (248, 113, 113), (74, 222, 128), (251, 191, 36),
         (96, 165, 250), (217, 120, 240), (34, 211, 238), (215, 218, 224)]  # fmt: skip
THEME = TerminalTheme((16, 18, 24), (215, 218, 224), _ANSI, _ANSI)


@dataclass(frozen=True)
class Shot:
    commands: tuple[str, ...]  # what follows `obi`
    columns: int = 112
    rows: int = 0  # keep this many lines of each command; 0 = all
    # The dataset's board was captured later than its stores end: show each at its own time.
    at: str = "stores"  # or "board"


_WAN = "--target tamarack-internet-gw --metric ifHCInOctets --interface sfp-sfpplus5-sycamore"
SHOTS: dict[str, Shot] = {
    "dashboard-tui": Shot(("dash tui",), rows=30, at="board"),
    "cli-dash": Shot(("dash show",), at="board"),
    "cli-health": Shot(("health status",), columns=126),
    "cli-metrics": Shot(
        (
            f"metrics history {_WAN} --since 24h",
            "metrics history --target tamarack-gw --metric cpuLoad --since 24h",
        ),
        columns=134,
    ),
    "cli-logs": Shot(('logs query --contains "link down" --since 2d --limit 8',), columns=132),
    "cli-config": Shot(
        ("configs history tamarack-gw", "configs diff tamarack-gw"), columns=120, rows=24
    ),
    "cli-unifi-detail": Shot(("unifi detail",), columns=132, rows=34),
    "cli-unifi-query": Shot(
        (
            "unifi query radio_history",
            "unifi query connection_problems",
            "unifi query events",
        ),
        columns=142,
    ),
    "cli-audit": Shot(
        ("audit stats --since 24h", "audit list --kind tool_call --since 12h --limit 8"),
        columns=126,
    ),
}

# Runs before any obi import: a fixed offset on the clock, and no network at all.
_CHILD = """
import datetime as _dt, os, socket, sys, time as _time
offset = float(os.environ["SHOT_OFFSET_S"])
_real_time, _real = _time.time, _dt.datetime
_time.time = lambda: _real_time() + offset
_time.time_ns = lambda: int(_time.time() * 1e9)
class _Meta(type):
    def __instancecheck__(cls, obj): return isinstance(obj, _real)
    def __subclasscheck__(cls, sub): return issubclass(sub, _real)
class _Shifted(_real, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None): return _real.now(tz) + _dt.timedelta(seconds=offset)
    @classmethod
    def utcnow(cls): return _real.now(_dt.UTC).replace(tzinfo=None) + _dt.timedelta(seconds=offset)
_dt.datetime = _Shifted
def _refuse(*a, **k): raise OSError("cli_shot: network is blocked")
socket.socket.connect = socket.socket.connect_ex = socket.socket.sendto = _refuse
socket.getaddrinfo = socket.create_connection = _refuse
if sys.argv[1] == "unifi":  # the demo's made-up controller answers (169)
    from obi.core.demo import invented_wifi
    from obi.core.drivers.unifi_detail import UnifiApi
    _answer = invented_wifi.controller(_time.time())
    def _made_up(self, settings, *, get=None):
        self._settings, self.get = invented_wifi.SETTINGS, _answer
    UnifiApi.__init__ = _made_up
if sys.argv[1:3] == ["dash", "tui"]:  # one frame of the full-screen view, not a session
    from rich.console import Console, Group
    from obi.cli.dash_tui import View, frame
    from obi.core.config import default_dash_state_dir
    from obi.core.dash import load_board
    board = load_board(default_dash_state_dir())
    view = View(selected=[t.signal for t in board.tiles].index("pipeline"), expanded={"pipeline"})
    width, height = int(os.environ["COLUMNS"]), int(os.environ["LINES"])
    Console().print(Group(*frame(board, view, int(_time.time() * 1e6), width, height)))
else:
    from obi.cli.main import app
    app()
"""


def run(command: str, dataset: Path, offset_s: float, columns: int, rows: int) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(REPO / "src"),
        "HOME": str(dataset),
        "XDG_STATE_HOME": str(dataset / "state"),
        "XDG_CONFIG_HOME": str(dataset / "config"),
        "XDG_CACHE_HOME": str(dataset / "cache"),
        "TERM": "xterm-256color",
        "FORCE_COLOR": "1",
        "COLUMNS": str(columns),
        "LINES": str(rows or 100),
        "SHOT_OFFSET_S": str(offset_s),
    }
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, *shlex.split(command)],
        env=env, cwd=dataset, capture_output=True, text=True, timeout=90,
    )  # fmt: skip
    if proc.returncode != 0:
        raise SystemExit(f"obi {command}: exit {proc.returncode}\n{proc.stdout}{proc.stderr}")
    # The copy's own path means nothing to a reader; show where the store really lives.
    pattern = rf"(?:/private)?{re.escape(str(dataset))}/state(?=/)"
    return re.sub(pattern, "~/.local/state", proc.stdout)


def compose(command: str, output: str, rows: int) -> Text:
    lines = Text.from_ansi(output).split("\n")
    while lines and not lines[-1].plain.strip():
        lines.pop()
    if command == "dash tui":  # it owns the whole screen: no prompt above it
        return Text("\n").join(lines)
    prompt = Text().append("$ ", "green").append(f"obi {command}", "bold")
    cut = [Text("…", "dim")] if rows and len(lines) > rows else []
    return Text("\n").join([prompt, *lines[: rows or None], *cut])


def rasterize(text: Text, columns: int, title: str, out: Path) -> None:
    with open(os.devnull, "w") as sink:
        console = Console(
            width=columns, record=True, force_terminal=True, color_system="standard", file=sink
        )
        console.print(text, no_wrap=True, overflow="crop")
    svg = console.export_svg(theme=THEME, title=title)
    # A local font, not the web font Rich links to.
    svg = re.sub(r"@font-face\s*\{.*?\}", "", svg, flags=re.S).replace("Fira Code", "Menlo")
    match = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', svg)
    assert match is not None, "Rich changed its SVG template"
    width, height = (round(float(n)) for n in match.groups())
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "shot.svg"
        page.write_text(svg, encoding="utf-8")
        subprocess.run(
            [CHROME, "--headless=new", "--disable-gpu", f"--user-data-dir={tmp}/profile",
             "--hide-scrollbars", "--no-first-run", "--default-background-color=00000000",
             f"--force-device-scale-factor={PIXEL_WIDTH / width}",
             f"--window-size={width},{height}",
             f"--screenshot={out.resolve()}", page.as_uri()],
            check=True, capture_output=True, timeout=60,
        )  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--dataset", type=Path, default=Path.home() / "obi-demo" / "dataset")
    parser.add_argument("--out", type=Path, default=REPO / "docs" / "images")
    parser.add_argument("--only", help="comma-separated shot names")
    parser.add_argument("--text", action="store_true", help="print the output instead")
    parser.add_argument("--try", dest="trial", help="print any other command's output")
    parser.add_argument("--at", choices=("stores", "board"), default="stores", help="for --try")
    args = parser.parse_args()

    names = args.only.split(",") if args.only else list(SHOTS)
    manifest = json.loads((args.dataset / "manifest.json").read_text())
    board = json.loads((args.dataset / "state/obi/dash/board.json").read_text())
    with tempfile.TemporaryDirectory(prefix="obi-cli-shot-") as tmp:
        copy = Path(tmp) / "demo"
        # -c: a copy-on-write clone (macOS), instant for the multi-hundred-MB stores
        subprocess.run(["cp", "-Rc", str(args.dataset), str(copy)], check=True)
        config = copy / "config" / "obi" / "config.toml"
        config.parent.mkdir(parents=True)
        (copy / "config.toml").rename(config)
        config.chmod(0o600)
        ends = {
            "board": board["generated_at_us"] / 1e6 + 20,
            "stores": datetime.fromisoformat(manifest["window"]["end"]).timestamp(),
        }

        if args.trial:
            print(run(args.trial, copy, ends[args.at] - time.time(), 130, 0))
            return

        def shoot(name: str) -> str:
            shot = SHOTS[name]
            offset_s = ends[shot.at] - time.time()
            parts = [
                compose(c, run(c, copy, offset_s, shot.columns, shot.rows), shot.rows)
                for c in shot.commands
            ]
            text = Text("\n\n").join(parts)
            if args.text:
                return f"--- {name}\n{text.plain}"
            out = args.out / f"{name}.png"
            title = " ".join(("obi " + shot.commands[0]).split()[:3])
            rasterize(text, shot.columns, title, out)
            return f"wrote {out} ({out.stat().st_size // 1024} KB)"

        with ThreadPoolExecutor(4) as pool:
            for line in pool.map(shoot, names):
                print(line)


if __name__ == "__main__":
    main()
