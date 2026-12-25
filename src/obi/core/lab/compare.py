"""What an upgrade changed (feature 158). Pure.

RouterOS rewrites its config when it upgrades: options are renamed, dropped, or split into new
menus. Most of that is harmless, so lines that only changed are grouped by the change, while an
entry with no counterpart, a link, or a route that is gone is reported as lost.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from obi.core.lab.convert import MGMT
from obi.core.lab.topology import config_lines

LinkStates = dict[str, dict[str, dict[str, str]]]

_ENTRY_RE = re.compile(r"^(/[a-z0-9 -]+?) (add|set)\b ?(.*)$")
_TOKEN_RE = re.compile(r'(?:[^\s"]|"(?:[^"\\]|\\.)*")+')
_SAME_ENTRY = 0.6


@dataclass(frozen=True)
class Snapshot:
    version: str
    export: str
    crashes: int
    links: LinkStates
    routes: dict[str, set[tuple[str, str]]]

    def links_up(self) -> int:
        return sum(_is_up(ends) for ends in self.links.values())

    def route_count(self) -> int:
        return sum(len(routes) for routes in self.routes.values())


@dataclass
class Change:
    menu: str
    what: str
    lines: list[str]

    @property
    def count(self) -> int:
        return len(self.lines)


@dataclass
class Comparison:
    changes: list[Change] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _is_up(ends: dict[str, dict[str, str]]) -> bool:
    return all(end["ospf"] == "Full" for end in ends.values())


def entries(export: str) -> list[tuple[str, str]]:
    """``(menu and verb, arguments)`` for each config line, without the lab's own.

    Some versions print a menu on its own line with its entries below, even in a terse export.
    """

    full: list[str] = []
    menu = ""
    text = re.sub(r"\\\r?\n\s*", "", export)
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("/"):
            menu = line
            full.append(line)
        elif menu and line.startswith(("add ", "set ")):
            full.append(f"{menu} {line}")
    found = []
    for line in config_lines("\n".join(full)):
        match = _ENTRY_RE.match(line)
        if match and MGMT not in line:
            found.append((f"{match.group(1)} {match.group(2)}", match.group(3).strip()))
    return found


def _tokens(arguments: str) -> list[str]:
    return _TOKEN_RE.findall(arguments)


def _delta(old: str, new: str) -> str:
    before, after = _tokens(old), _tokens(new)
    gone = [t for t in before if t not in after]
    fresh = [t for t in after if t not in before]
    parts = ["no longer lists " + " ".join(gone)] if gone else []
    parts += ["now has " + " ".join(fresh)] if fresh else []
    return "; ".join(parts) or "reordered"


def compare(before: Snapshot, after: Snapshot) -> Comparison:
    result = Comparison()
    _compare_config(before.export, after.export, result)
    for name, ends in before.links.items():
        if _is_up(ends) and not _is_up(after.links.get(name, {}) or {"": {"ospf": "none"}}):
            result.problems.append(f"link {name}")
        elif any(
            end["bfd"] == "up" and after.links[name][router]["bfd"] != "up"
            for router, end in ends.items()
        ):
            result.problems.append(f"BFD on link {name}")
    for router, routes in before.routes.items():
        # Another path to the same place is a change, not a loss.
        still = {destination for destination, _ in after.routes.get(router, set())}
        for destination in sorted({d for d, _ in routes} - still):
            result.problems.append(f"route to {destination} on {router}")
    if after.crashes > before.crashes:
        result.problems.append("stability: RouterOS logged a service malfunction")
    return result


def _compare_config(old: str, new: str, result: Comparison) -> None:
    gone: dict[str, list[str]] = defaultdict(list)
    fresh: dict[str, list[str]] = defaultdict(list)
    remaining = entries(new)
    for item in entries(old):
        if item in remaining:
            remaining.remove(item)
        else:
            gone[item[0]].append(item[1])
    for menu, arguments in remaining:
        fresh[menu].append(arguments)
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for menu, lines in gone.items():
        for line in lines:
            candidates = fresh.get(menu, [])
            scored = [(_likeness(line, other), other) for other in candidates]
            score, best = max(scored, default=(0.0, ""))
            # A `set` line has only one counterpart, however much of it changed.
            if best and (score >= _SAME_ENTRY or menu.endswith(" set")):
                candidates.remove(best)
                grouped[(menu, _delta(line, best))].append(f"{line}  →  {best}")
            elif menu.endswith(" set"):
                grouped[(menu, "back to defaults, or no longer listed")].append(line)
            else:
                result.problems.append(f"config {menu} {line}"[:200])
    for menu, lines in fresh.items():
        if lines:
            grouped[(menu, "new")].extend(lines)
    result.changes = [Change(menu, what, lines) for (menu, what), lines in grouped.items()]


def _likeness(a: str, b: str) -> float:
    return SequenceMatcher(None, _tokens(a), _tokens(b), autojunk=False).ratio()
