"""Stored logs to a replayed incident list, and its text (feature 145, US5)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, tzinfo

from obi.core.dash import Board
from obi.core.incidents.engine import Incident
from obi.core.incidents.events import Event, classify
from obi.core.incidents.map import SiteMap
from obi.core.incidents.replay import Replay
from obi.core.maintenance import Maintenance

Row = tuple[str, int, str, str, str, str]


def fleet_names(board: Board) -> list[str]:
    return [i.label for tile in board.tiles if tile.signal == "fleet" for i in tile.items]


def allowed_by(maintenance: Maintenance, ignore_names: Iterable[str]) -> Callable[[str, str], bool]:
    ignored = [name.lower() for name in ignore_names]

    def allowed(host: str, name: str) -> bool:
        if maintenance.log_host(host) or maintenance.link(name):
            return False
        return not any(part in name.lower() for part in ignored)

    return allowed


def read_events(
    rows: Iterable[Row], sites: SiteMap, allowed: Callable[[str, str], bool]
) -> list[Event]:
    return [event for row in rows if (event := classify(row, sites, allowed))]


def describe_origin(incident: Incident) -> str:
    kind, name = incident.origin_kind, incident.origin
    if kind == "site":
        return f"{name} is down"
    if kind == "link":
        return f"link {name.replace('~', ' - ').removesuffix(' - -')} is down"
    if kind == "device":
        return f"{name} is unreachable"
    if kind == "hub":
        return f"several links at {name} are down"
    if kind == "homes":
        count = sum(m.backbone for m in incident.members.values())
        return f"{count} home routers behind {name} are down"
    if kind == "internet":
        return "the internet is down; the local network is not"
    if kind == "view":
        return f"obi's own connection at {name} is down"
    return "several failures, no single origin"


def list_places(names: Collection[str]) -> str:
    """Sites by name; home routers (the only places with a hyphen) as a number when many."""

    homes = [n for n in names if "-" in n]
    if len(homes) <= 3:
        return ", ".join(names)
    return ", ".join([*(n for n in names if "-" not in n), f"{len(homes)} home routers"])


def _when(us: int | None, tz: tzinfo) -> str:
    return datetime.fromtimestamp(us / 1e6, tz).strftime("%m-%d %H:%M:%S") if us else "still open"


def describe(incident: Incident, tz: tzinfo) -> str:
    """One incident on one line."""

    end = incident.recovered_us
    took = f" ({(end - incident.began_us) / 60e6:.0f} min)" if end else ""
    text = f"{incident.id}  {_when(incident.began_us, tz)} to {_when(end, tz)}{took}  "
    text += describe_origin(incident)
    if incident.behind:
        text += f"; behind it: {list_places(incident.behind)}"
    if incident.reopens:
        text += f"; came back and failed again {len(incident.reopens)}x"
    if incident.cause:
        text += f"; logged cause: {incident.cause.replace('_', ' ')}"
    if incident.merged_into:
        text += f"; merged into {incident.merged_into}"
    return text


def describe_fully(
    incident: Incident,
    effects: list[tuple[int, str, str, str]],
    tz: tzinfo,
    lines: int = 60,
    withheld: list[tuple[int, str, str]] | None = None,
) -> str:
    """What failed, every line of evidence, and what obi did or would have done about it."""

    out = [describe(incident, tz), "", "Affected:"]
    for member in sorted(incident.members.values(), key=lambda m: m.down_us):
        state = "down" if member.down else "back"
        out.append(f"  {_when(member.down_us, tz)}  {member.item} ({member.fault}, {state})")
    timeline = sorted(incident.timeline)
    out += ["", "Evidence:"]
    out += [f"  {_when(at, tz)}  {text}" for at, text in timeline[:lines]]
    if len(timeline) > lines:
        out.append(f"  … and {len(timeline) - lines} more")
    if effects:
        silent = all(state == "silent" for *_, state in effects)
        out += ["", "Would have done (silent):" if silent else "Messages:"]
        for at, kind, reason, state in effects[:lines]:
            note = "" if silent else f" ({'sent' if state == 'done' else state})"
            out.append(f"  {_when(at, tz)}  {kind}: {reason}{note}")
    if withheld:
        out += ["", f"Other alerts not sent because this told them: {len(withheld)}"]
        out += [f"  {_when(at, tz)}  {source}: {text}" for at, source, text in withheld[-lines:]]
    return "\n".join(out)


def render_blind(periods: list[tuple[int, int | None, str]], tz: tzinfo) -> list[str]:
    return [f"obi could not see: {_when(a, tz)} to {_when(b, tz)} ({why})" for a, b, why in periods]


def render_replay(result: Replay, tz: tzinfo, days: float) -> str:
    lines = [describe(i, tz) for i in result.engine.incidents if i.announced_us is not None]
    states = Counter(i.state for i in result.engine.incidents)
    sent = sum(e.kind in ("post", "reply") for _, e in result.effects)
    readings = sum(e.kind == "read" for _, e in result.effects)
    lines.append(
        f"{result.openers} failure events gave {len(lines)} incidents and {states['blip']} brief "
        f"drops (recorded only): {sent} messages, {sent / days:.1f} a day; "
        f"{readings / days:.1f} model readings a day"
    )
    return "\n".join(lines)
