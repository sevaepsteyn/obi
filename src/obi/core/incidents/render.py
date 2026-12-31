"""The words of incident messages (feature 148): recorded facts in, Slack text out. No model."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo

from obi.core.incidents.engine import Incident
from obi.core.incidents.history import describe_origin, list_places

HOUR_US = 3_600_000_000
RECUR_DAYS = 30


@dataclass(frozen=True)
class Recurrence:
    """Earlier outages of the same origin in the last 30 days: when each ended."""

    returns_us: tuple[int, ...] = ()

    def usual_return(self, tz: tzinfo) -> str | None:
        """The time of day it tends to come back, when at least half the returns agree on one."""

        if len(self.returns_us) < 3:
            return None
        minutes = []
        for us in self.returns_us:
            at = datetime.fromtimestamp(us / 1e6, tz)
            minutes.append(at.hour * 60 + at.minute)
        # The day is a circle: measure from its busiest direction, so midnight splits nothing.
        angles = [m / 1440 * math.tau for m in minutes]
        middle = math.atan2(sum(map(math.sin, angles)), sum(map(math.cos, angles)))
        centre = middle / math.tau * 1440
        offsets = [(m - centre + 720) % 1440 - 720 for m in minutes]
        low, median, high = statistics.quantiles(offsets, n=4, method="inclusive")
        if high - low > 90:
            return None
        usual = round((centre + median) / 5) * 5 % 1440
        return f"{int(usual) // 60:02d}:{int(usual) % 60:02d}"


def escape(text: str) -> str:
    """Device text can neither format, link, nor mention anyone."""

    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return "".join(c for c in text if c not in "*`~").replace("\n", " ")


def when(us: int, tz: tzinfo) -> str:
    return datetime.fromtimestamp(us / 1e6, tz).strftime("%a %H:%M")


def duration(us: int) -> str:
    minutes = max(1, round(us / 60_000_000))
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{hours // 24} days {hours % 24} h"


def _ordinal(n: int) -> str:
    suffix = "th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _cause(incident: Incident) -> str:
    return escape((incident.cause or "").replace("_", " "))


def _left(incident: Incident) -> str:
    return f"Still down: {escape(', '.join(n.replace('~', ' - ') for n in incident.left))}"


def headline(incident: Incident, tz: tzinfo) -> str:
    """One line: what, and from when to when."""

    what = escape(describe_origin(incident))
    end = incident.recovered_us
    if end is None or incident.down:
        icon = ":red_circle:" if incident.severity == "outage" else ":large_orange_circle:"
        return f"{icon} *{what}* since {when(incident.began_us, tz)}"
    past = what.replace(" is ", " was ", 1).replace(" are ", " were ", 1)
    if incident.origin_kind == "internet":
        past = "the internet was down; the local network was not"
    span = f"{when(incident.began_us, tz)} to {when(end, tz)}"
    return f":white_check_mark: *{past}* {span} ({duration(end - incident.began_us)})"


def opening(incident: Incident, recurrence: Recurrence, tz: tzinfo) -> str:
    """The first message. Always the present state: it is edited as that changes."""

    over = incident.recovered_us is not None and not incident.down
    lines = [headline(incident, tz)]
    if incident.behind:
        lines.append(f"Cut off behind it: {escape(list_places(incident.behind))}")
    if incident.origin_kind in ("none", "hub", "homes"):
        named = [m.item.replace("~", " - ") for m in incident.members.values() if m.backbone]
        more = f" and {len(named) - 8} more" if len(named) > 8 else ""
        lines.append(f"Affected: {escape(', '.join(named[:8]))}{more}")
    if not over:
        seen = any(
            name.startswith("dash:") and sensor.up_us is None
            for member in incident.members.values()
            for name, sensor in member.sensors.items()
        )
        lines.append("The dashboard confirms it." if seen else "Not confirmed by ping yet.")
    if incident.reopens:
        times = len(incident.reopens)
        lines.append(f"Came back and failed again {times} time{'s' if times > 1 else ''}.")
    if over and incident.left:
        lines.append(_left(incident))
    if incident.cause:
        lines.append(f"Logged cause: {_cause(incident)}")
    count = len(recurrence.returns_us)
    if count:
        text = f"{_ordinal(count + 1)} time in {RECUR_DAYS} days"
        usual = recurrence.usual_return(tz)
        lines.append(f"{text}; it usually returns around {usual}." if usual else f"{text}.")
    return "\n".join([*lines, incident.id])


def reply(incident: Incident, reason: str, at_us: int, tz: tzinfo) -> str:
    """One piece of news in the thread. ``reason`` is the engine's own word for it."""

    if reason.startswith("now also "):
        return f"Now also down: {escape(reason.removeprefix('now also '))}"
    if reason.startswith("cause: "):
        return f"Logged cause: {escape(reason.removeprefix('cause: ').replace('_', ' '))}"
    if reason.startswith("merged into "):
        return f"Continues in {reason.removeprefix('merged into ')}"
    if reason == "recovered":
        end = incident.recovered_us if incident.recovered_us is not None else at_us
        text = f":white_check_mark: Back after {duration(end - incident.began_us)}"
        return f"{text}. {_left(incident)}" if incident.left else text
    if reason == "down again":
        return f":red_circle: Down again, {when(at_us, tz)}"
    if "flapping" in reason:
        times = len(incident.reopens) + 1
        since = when(incident.reopens[0] if incident.reopens else incident.began_us, tz)
        return f":large_orange_circle: Going up and down: {times} times since {since}"
    if reason == "open":
        return f"Still down after {duration(at_us - incident.began_us)}"
    return escape(reason)


def summary(incidents: Sequence[Incident], tz: tzinfo) -> str:
    """Several incidents that came and went while nothing could be sent."""

    lines = [f"While I could not send messages, {len(incidents)} incidents came and went:"]
    lines += [f"• {headline(i, tz)}  {i.id}" for i in incidents[:40]]
    if len(incidents) > 40:
        lines.append(f"… and {len(incidents) - 40} more: `obi incidents list`")
    return "\n".join(lines)


def blind_notice(from_us: int, to_us: int | None, reason: str, tz: tzinfo) -> str:
    why = escape(reason)
    if to_us is None:
        return (
            f":eye: *I can't see the network* since {when(from_us, tz)}: {why}.\n"
            "Nothing I report about devices is current."
        )
    return (
        f":eye: I could not see the network {when(from_us, tz)} to {when(to_us, tz)}: {why}.\n"
        "I have read the logs of that time since."
    )
