"""Which sites exist and which links join them, taken from device names (feature 145, R4).

Every backbone radio is named for the two sites it joins, so the monitored device list alone gives
the network's shape. It is complete before a failure and needs no live source during one.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

from obi.core.dash import link_group, pager_sites

Edge = tuple[str, str]

_TOKEN = re.compile(r"[^0-9a-z]+")


@dataclass(frozen=True)
class Place:
    """What an event is about: a link between two sites, or a device at one."""

    item: str
    kind: str  # "link" | "device" | "internet"
    sites: tuple[str, ...]


def _never(_name: str) -> bool:
    return False


@dataclass
class SiteMap:
    """Sites and links as last known to work."""

    home: str
    sites: frozenset[str]
    links: dict[str, Edge] = field(default_factory=dict)
    gateways: dict[str, set[str]] = field(default_factory=dict)
    #: Home routers (165): each is a place of its own, reached through one site. Name → that site.
    homes: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        names: Iterable[str],
        *,
        home: str,
        extra_sites: Iterable[str] = (),
        extra_links: Iterable[Edge] = (),
        homes: Iterable[tuple[str, str]] = (),
        excluded: Callable[[str], bool] = _never,
    ) -> SiteMap:
        """``excluded`` drops devices in maintenance: a link known to be off is not a path.

        ``homes`` pairs a name pattern with the site those routers hang off.
        """

        names, homes = list(names), list(homes)
        behind = {
            name.lower(): site
            for name in names
            for pattern, site in reversed(homes)  # the first that matches wins
            if fnmatchcase(name.lower(), pattern)
        }
        result = cls(
            home=home,
            sites=pager_sites([n for n in names if n.lower() not in behind], [*extra_sites, home]),
        )
        for name in names:
            if excluded(name):
                continue
            site = behind.get(name.lower())
            if site is not None:
                home_router = name.lower()
                result.homes[home_router] = site
                result.gateways[home_router] = {home_router}
                result.links[f"{home_router}~{site}~-"] = (home_router, site)
                continue
            place = result.locate(name)
            if place is None:
                continue
            if place.kind == "link":
                result.links[place.item] = (place.sites[0], place.sites[1])
            elif "gw" in _TOKEN.split(name.lower())[1:]:
                result.gateways.setdefault(place.sites[0], set()).add(place.item)
        for a, b in extra_links:
            first, second = sorted((a, b))
            result.links[f"{first}~{second}~-"] = (first, second)
        return result

    def locate(self, name: str, host: str | None = None) -> Place | None:
        """Place a name. ``host`` completes a one-ended link name such as ``peer-siteb-60``."""

        if name.lower() in self.homes:
            return Place(name.lower(), "device", (name.lower(),))
        group = link_group(name, self.sites)
        if group is None and host:
            far = [t for t in _TOKEN.split(name.lower()) if t in self.sites]
            near = next((t for t in _TOKEN.split(host.lower()) if t in self.sites), None)
            if len(set(far)) == 1 and near and near != far[0]:
                group = link_group(f"{near}-{name}", self.sites)
        if group is not None:
            return Place(group.key, "link", (group.site_a, group.site_b))
        site = next((t for t in _TOKEN.split(name.lower()) if t in self.sites), None)
        return Place(name.lower(), "device", (site,)) if site and host is None else None

    def is_backbone(self, place: Place) -> bool:
        """A site-to-site link or a site's gateway, as opposed to equipment that hangs off one."""

        return place.kind in ("link", "internet") or place.item in self.gateways.get(
            place.sites[0], ()
        )

    def cut_off(self, failed: Collection[str], dark: Collection[str] = ()) -> frozenset[str]:
        """Sites that lose their connection to home when ``failed`` links and devices are down.

        ``dark`` names sites taken to be down as a whole.
        """

        return self._reach(()) - self._reach(failed, dark)

    def neighbours(self, site: str) -> set[str]:
        return {b if a == site else a for a, b in self.links.values() if site in (a, b)}

    def _reach(self, failed: Collection[str], down: Collection[str] = ()) -> frozenset[str]:
        dark = {s for s, gws in self.gateways.items() if gws and gws <= set(failed)} | set(down)
        joined: dict[str, set[str]] = {}
        for key, (a, b) in self.links.items():
            if key not in failed and a not in dark and b not in dark:
                joined.setdefault(a, set()).add(b)
                joined.setdefault(b, set()).add(a)
        seen, todo = {self.home}, [self.home]
        while todo:
            for site in joined.get(todo.pop(), ()):
                if site not in seen:
                    seen.add(site)
                    todo.append(site)
        return frozenset(seen)
