"""Turn log lines into the few events that matter to an incident (feature 145).

Anything not recognised here is not an event: a new kind is a deliberate addition (FR-003).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from obi.core.incidents.map import Place, SiteMap

DOWN, UP, CAUSE = "down", "up", "cause"

_NETWATCH = re.compile(r"event (down|up) \[ (.+?) \]")
_OSPF = re.compile(r"%(\S+) \}.*state: (\S+) \} state change to (\S+)")
_INTERFACE = re.compile(r"(\S*ptp\S*) link (down|up)\b")
_OUTAGE = re.compile(r"^(\S+) outage (started|cleared)")
_CONTROLLER = re.compile(r"^`(\S+)` (has been disconnected from|connected to) UISP")
#: Netwatch targets every gateway has for reaching the internet, named ``<router>-google``.
_INTERNET_PROBE = re.compile(r"-(google|cloudflare)$")
_POWER_LOSS = "rebooted without proper shutdown"
_OPERATOR = re.compile(r"router (?:was )?rebooted by (\S+)")


@dataclass(frozen=True)
class Event:
    """Something that happened. ``sensor`` is who says so: a link is up when no sensor objects."""

    key: str
    at_us: int
    source: str  # "syslog" | "controller" | "dash"
    kind: str
    place: Place
    fault: str
    sensor: str
    text: str
    #: An "up" that shows the whole link carries traffic, not just that one device answered.
    proves: bool = False


def _allow(_host: str, _name: str) -> bool:
    return True


def classify(
    row: tuple[str, int, str, str, str, str],
    sites: SiteMap,
    allowed: Callable[[str, str], bool] = _allow,
) -> Event | None:
    """``row`` is ``(dedup_key, ts_us, host, topics, message, collectors)`` of the log store.

    ``allowed`` carries the maintenance and ignore settings. UniFi is collected, never acted on.
    """

    key, at_us, host, topics, message, collectors = row
    if collectors == "unifi":
        return None

    def event(kind: str, name: str, fault: str, *, link: bool, source: str = "syslog",
              ) -> Event | None:  # fmt: skip
        place = sites.locate(name, host if link else None)
        if place is None or not allowed(host, name):
            return None
        sensor = f"{source}:{name}" if source == "controller" else f"{host}:{name}"
        proves = kind == UP and fault == "link_down"
        text = f"{host}: {message}"[:300]
        return Event(key, at_us, source, kind, place, fault, sensor, text, proves)

    if topics.startswith("uisp"):
        if match := _OUTAGE.match(message):
            kind = DOWN if match[2] == "started" else UP
            return event(kind, match[1], "unreachable", link=False, source="controller")
        if match := _CONTROLLER.match(message):
            kind = UP if match[2] == "connected to" else DOWN
            return event(kind, match[1], "unreachable", link=False, source="controller")
        return None
    if _POWER_LOSS in message:
        return event(CAUSE, host, "power_loss", link=False)
    if match := _OPERATOR.search(message):
        return event(CAUSE, host, "operator_restart", link=False)
    if match := _NETWATCH.search(message):
        if _INTERNET_PROBE.search(match[2]):
            near = sites.locate(host)
            # A site further out also loses the internet when its own link drops; home does not.
            if near is None or near.sites != (sites.home,) or not allowed(host, match[2]):
                return None
            place = Place("internet", "internet", near.sites)
            text = f"{host}: {message}"[:300]
            return Event(
                key, at_us, "syslog", match[1], place, "internet", f"{host}:{match[2]}", text
            )
        return event(match[1], match[2], "link_down", link=True)
    if "ospf" in topics and (match := _OSPF.search(message)):
        if (match[2] == "Full") == (match[3] == "Full"):
            return None
        return event(UP if match[3] == "Full" else DOWN, match[1], "link_down", link=True)
    if match := _INTERFACE.search(message):
        return event(match[2], match[1], "port_down", link=True)
    return None
