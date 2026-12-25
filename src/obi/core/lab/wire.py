"""The lab's cabling: relays Ethernet frames between routers (feature 157).

One unix datagram socket per router port. A frame is matched by the port and VLAN tag it left on,
retagged for the far end (the lab leaves out the switches that did this), and passed on at once,
late, or not at all, as ``faults.json`` says. It opens unix sockets only
(contracts/isolation.md).

Run by :mod:`obi.core.lab.runner` as ``python -m obi.core.lab.wire <lab dir>``.
"""

from __future__ import annotations

import contextlib
import heapq
import json
import random
import selectors
import signal
import socket
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FAULTS = "faults.json"
_DOT1Q = b"\x81\x00"
_REREAD_S = 0.2
_MAX_QUEUE_S = 0.5  # a rate-limited link drops what would wait longer, as a radio does
_BUFFER = 1 << 20

Port = tuple[str, str]  # (router, hardware port)


def split_tag(frame: bytes) -> tuple[int | None, bytes, bytes]:
    """``(vlan, priority bits, frame without the tag)``; a priority tag is no VLAN."""

    if len(frame) >= 18 and frame[12:14] == _DOT1Q:
        control = int.from_bytes(frame[14:16], "big")
        return (control & 0xFFF) or None, frame[14:16], frame[:12] + frame[16:]
    return None, b"\x00\x00", frame


def add_tag(frame: bytes, vlan: int, control: bytes = b"\x00\x00") -> bytes:
    value = (int.from_bytes(control, "big") & 0xF000) | vlan
    return frame[:12] + _DOT1Q + value.to_bytes(2, "big") + frame[12:]


@dataclass
class _Direction:
    link: str
    sender: str
    out: Port
    vlan: int | None
    free_at: float = 0.0


@dataclass
class Wire:
    """The relay's decisions, free of sockets and clocks so they can be tested."""

    links: list[dict[str, Any]]
    chance: Callable[[], float] = random.random
    faults: dict[str, dict[str, Any]] = field(default_factory=dict)
    unmatched: int = 0

    def __post_init__(self) -> None:
        self._routes: dict[tuple[Port, int | None], _Direction] = {}
        for link in self.links:
            for here, there in ((0, 1), (1, 0)):
                near, far = link["ends"][here], link["ends"][there]
                way = _Direction(
                    link["name"], near["router"], (far["router"], far["ports"][0]), far["vlan"]
                )
                for port in near["ports"]:
                    self._routes[(near["router"], port), near["vlan"]] = way

    def forward(self, port: Port, frame: bytes, now: float) -> tuple[float, Port, bytes] | None:
        """When and where ``frame`` comes out, or None if it does not."""

        vlan, control, bare = split_tag(frame)
        way = self._routes.get((port, vlan))
        if way is None:
            self.unmatched += 1
            return None
        fault = self.faults.get(way.link, {})
        if fault.get("cut") or way.sender in fault.get("mute", ()):
            return None
        if self.chance() * 100 < fault.get("loss", 0):
            return None
        out = add_tag(bare, way.vlan, control) if way.vlan is not None else bare
        due = now
        if fault.get("rate"):
            start = max(now, way.free_at)
            if start - now > _MAX_QUEUE_S:
                return None
            due = way.free_at = start + len(out) * 8 / (fault["rate"] * 1e6)
        jitter = fault.get("jitter", 0) * (2 * self.chance() - 1) if fault.get("jitter") else 0
        due += max(0.0, fault.get("delay", 0) + jitter) / 1000
        return due, way.out, out


def read_faults(path: Path, current: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The faults to apply now: none without a file, and ``current`` if it cannot be read."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return current
    return data if isinstance(data, dict) else current


def serve(directory: Path) -> None:
    layout = json.loads((directory / "wire.json").read_text(encoding="utf-8"))
    wire = Wire(layout["links"])
    selector = selectors.DefaultSelector()
    sockets: dict[Port, tuple[socket.socket, str]] = {}
    for row in layout["ports"]:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            sock.setsockopt(socket.SOL_SOCKET, option, _BUFFER)
        sock.setblocking(False)
        Path(row["wire"]).unlink(missing_ok=True)
        sock.bind(row["wire"])
        port = (row["router"], row["port"])
        sockets[port] = (sock, row["router_socket"])
        selector.register(sock, selectors.EVENT_READ, port)

    running = True

    def stop(*_: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    waiting: list[tuple[float, int, Port, bytes]] = []
    serial = 0
    reread_at = 0.0

    def send(port: Port, frame: bytes) -> None:
        sock, target = sockets[port]
        # Powered off, or its buffer is full: the frame is lost, as on a cable.
        with contextlib.suppress(OSError):
            sock.sendto(frame, target)

    while running:
        now = time.monotonic()
        if now >= reread_at:
            wire.faults = read_faults(directory / FAULTS, wire.faults)
            reread_at = now + _REREAD_S
        while waiting and waiting[0][0] <= now:
            _, _, port, frame = heapq.heappop(waiting)
            send(port, frame)
        until = min(reread_at, waiting[0][0]) if waiting else reread_at
        for key, _ in selector.select(max(0.0, until - now)):
            assert isinstance(key.fileobj, socket.socket)
            for _ in range(64):
                try:
                    frame = key.fileobj.recv(65536)
                except OSError:
                    break
                now = time.monotonic()
                result = wire.forward(key.data, frame, now)
                if result is None:
                    continue
                due, out, body = result
                if due <= now:
                    send(out, body)
                else:
                    serial += 1
                    heapq.heappush(waiting, (due, serial, out, body))


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
