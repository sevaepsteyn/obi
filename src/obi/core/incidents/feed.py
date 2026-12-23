"""Where events come from: collectors' live logs, the log store, and the dashboard (feature 145)."""

from __future__ import annotations

import contextlib
import hashlib
import queue
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from obi.core import logstore
from obi.core.dash import Board
from obi.core.incidents.events import DOWN, UP, Event
from obi.core.incidents.map import SiteMap

Row = tuple[str, int, str, str, str, str]

RETRY_FIRST_S, RETRY_MAX_S = 5.0, 300.0
QUEUE_MAX = 50_000


def parse_live(line: str, collector: str, now: datetime, tz: tzinfo) -> Row | None:
    """A line of a collector's combined file, as the row the log store will later hold for it.

    The key is the store's own, so the same line arriving again with the next sync is recognised.
    """

    parts = line.split(None, 4)
    if len(parts) < 5:
        return None
    today = now.astimezone(tz).date()
    for day in (today, today - timedelta(days=1), today + timedelta(days=1)):
        if parts[0] == day.strftime("%b") and parts[1] == str(day.day):
            event = logstore.parse_line(day, collector, parts[3], line, tz=tz)
            break
    else:
        return None
    if event is None:
        return None
    ts_us = int(event.ts.timestamp() * 1_000_000)
    key = hashlib.sha256(f"{ts_us}\x1f{event.host}\x1f{event.message}".encode()).hexdigest()
    return (key, ts_us, event.host, event.topics, event.message, collector)


@dataclass
class TailState:
    connected: bool = False
    last_line_s: float = 0.0
    error: str = ""


class LiveTail:
    """Follow one collector's combined log over SSH. Reads only; the command is fixed.

    The collector's file stays the record: a line missed here arrives with the next log sync.
    """

    def __init__(
        self,
        address: str,
        path: str,
        out: queue.Queue[tuple[str, str]],
        *,
        user: str,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    ) -> None:
        self.name = address.split(".")[0]
        self.state = TailState()
        self._out = out
        self._popen = popen
        self._stop = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self.command = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2", f"{user}@{address}", f"tail -n 0 -F {shlex.quote(path)}",
        ]  # fmt: skip

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"tail-{self.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            with contextlib.suppress(OSError):
                proc.terminate()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _run(self) -> None:
        wait = RETRY_FIRST_S
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._follow()
            except OSError as exc:
                self.state.error = str(exc)
            self.state.connected = False
            if time.monotonic() - started > 60:
                wait = RETRY_FIRST_S  # it had worked: come back quickly
            self._stop.wait(wait)
            wait = min(wait * 2, RETRY_MAX_S)

    def _follow(self) -> None:
        # stderr joins stdout so an unread pipe can never block ssh; its lines do not parse.
        proc = self._popen(
            self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1,
        )  # fmt: skip
        self._proc = proc
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                if self._stop.is_set():
                    return
                if line.startswith(("ssh:", "tail:")) or "ermission denied" in line:
                    self.state.error = line.strip()[:200]
                    continue
                self.state.connected, self.state.error = True, ""
                self.state.last_line_s = time.time()
                with contextlib.suppress(queue.Full):  # the log sync will bring it
                    self._out.put_nowait((self.name, line))
        finally:
            with contextlib.suppress(OSError):
                proc.terminate()
            proc.wait()


def board_events(board: Board, sites: SiteMap) -> list[Event]:
    """Every backbone-relevant item's present state. The engine ignores what it already knows.

    A radio that answers says nothing about its link, only the link's own monitor does.
    """

    events = []
    for tile in board.tiles:
        if tile.signal not in ("fleet", "netwatch"):
            continue
        for item in tile.items:
            place = sites.locate(item.label)
            if item.maintenance is not None or place is None or item.state == "stale":
                continue
            watched = tile.signal == "netwatch"
            if watched and place.kind != "link":
                continue
            down = item.state == "red"
            at_us = board.generated_at_us
            if down and item.since_us is not None:
                at_us = min(at_us, item.since_us)
            events.append(
                Event(
                    key=f"dash:{tile.signal}:{item.key}:{board.generated_at_us}",
                    at_us=at_us,
                    source="dash",
                    kind=DOWN if down else UP,
                    place=place,
                    fault="link_down" if watched else "unreachable",
                    sensor=f"dash:{tile.signal}:{item.key}",
                    text=f"dashboard: {item.label} {item.detail or item.state}"[:300],
                    proves=watched and item.state == "green",
                )
            )
    return events
