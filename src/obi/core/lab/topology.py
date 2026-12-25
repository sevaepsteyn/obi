"""Work out the links between routers from their config backups (feature 157). Pure.

A backup never says what a port is cabled to, but both ends of a point-to-point link carry
addresses that name each other: a shared ``/31`` or ``/30``, or a ``/32`` whose ``network`` is the
far end. Each address is then followed down through VLAN, bridge and bond to a hardware port.
"""

from __future__ import annotations

import ipaddress
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

_KV_RE = re.compile(r'([A-Za-z0-9.-]+)=("(?:[^"\\]|\\.)*"|\S*)')
_CONTINUATION_RE = re.compile(r"\\\r?\n\s*")
_DEFAULT_NAME_RE = re.compile(r"\[\s*find\s+default-name=(\S+)\s*\]")
_MODEL_RE = re.compile(r"^#\s*model\s*=\s*(\S+)", re.MULTILINE)
_TUNNELS = (
    "wireguard", "vxlan", "eoip", "gre", "ipip", "l2tp-client", "sstp-client", "ovpn-client",
)  # fmt: skip


def config_lines(text: str) -> list[str]:
    """The commands of a terse export, with wrapped lines joined."""

    joined = _CONTINUATION_RE.sub("", text)
    return [line.strip() for line in joined.splitlines() if line.startswith("/")]


def _values(line: str) -> dict[str, str]:
    return {key: value.strip('"') for key, value in _KV_RE.findall(line)}


def _vlan_ids(spec: str) -> set[int]:
    found: set[int] = set()
    for part in filter(None, spec.split(",")):
        low, _, high = part.partition("-")
        if low.isdigit() and (not high or high.isdigit()):
            found.update(range(int(low), int(high or low) + 1))
    return found


@dataclass(frozen=True)
class Attachment:
    """Where a link meets a router: interchangeable hardware ports, and the VLAN tag used there."""

    ports: tuple[str, ...]
    vlan: int | None = None


@dataclass
class RouterConfig:
    """The parts of one router's export that decide its cabling."""

    name: str
    text: str
    model: str | None = None
    ports: dict[str, str] = field(default_factory=dict)  # interface name -> hardware port name
    disabled: set[str] = field(default_factory=set)
    vlans: dict[str, tuple[str, int]] = field(default_factory=dict)
    bonds: dict[str, tuple[str, ...]] = field(default_factory=dict)
    bridges: set[str] = field(default_factory=set)
    tunnels: set[str] = field(default_factory=set)
    members: list[dict[str, str]] = field(default_factory=list)
    bridge_vlans: list[dict[str, str]] = field(default_factory=list)
    addresses: list[dict[str, str]] = field(default_factory=list)

    @classmethod
    def parse(cls, name: str, text: str) -> RouterConfig:
        model = _MODEL_RE.search(text)
        cfg = cls(name=name, text=text, model=model.group(1) if model else None)
        for line in config_lines(text):
            values = _values(line)
            own = values.get("name", "")
            off = values.get("disabled") == "yes"
            if line.startswith("/interface ethernet set"):
                match = _DEFAULT_NAME_RE.search(line)
                if match is None:
                    continue
                own = values.get("name", match.group(1))
                cfg.ports[own] = match.group(1)
            elif line.startswith("/interface vlan add"):
                vid = values.get("vlan-id", "1")
                cfg.vlans[own] = (values.get("interface", ""), int(vid) if vid.isdigit() else 0)
            elif line.startswith("/interface bonding add"):
                cfg.bonds[own] = tuple(filter(None, values.get("slaves", "").split(",")))
            elif line.startswith("/interface bridge add"):
                cfg.bridges.add(own)
            elif line.startswith("/interface bridge port add"):
                cfg.members.append(values)
                continue
            elif line.startswith("/interface bridge vlan add"):
                cfg.bridge_vlans.append(values)
                continue
            elif line.startswith("/ip address add"):
                cfg.addresses.append(values)
                continue
            elif any(line.startswith(f"/interface {kind} add") for kind in _TUNNELS):
                cfg.tunnels.add(own)
            else:
                continue
            if off:
                cfg.disabled.add(own)
        return cfg

    def attach(self, interface: str) -> Attachment | str:
        """Follow ``interface`` to hardware; a string is the reason it cannot be followed."""

        if interface in self.disabled:
            return f"{interface} is disabled"
        if interface in self.tunnels:
            return f"{interface} is a tunnel"
        if interface in self.bonds:
            live = [s for s in self.bonds[interface] if s not in self.disabled]
            ports = tuple(self._port(s) for s in live)
            return Attachment(ports) if ports else f"{interface} has no enabled port"
        if interface in self.vlans:
            parent, vid = self.vlans[interface]
            if parent in self.bridges:
                return self._through_bridge(parent, vid, interface)
            below = self.attach(parent)
            if isinstance(below, str):
                return below
            if below.vlan is not None:
                return f"{interface} is a VLAN inside a VLAN"
            return Attachment(below.ports, vid)
        if interface in self.bridges:
            return f"{interface} is a bridge or loopback"
        if interface.startswith("*"):
            return f"{interface} no longer exists on the router"
        if interface in self.ports or interface in self.ports.values() or _is_port(interface):
            return Attachment((self._port(interface),))
        return f"{interface} is not a port, VLAN or bond"

    def _port(self, name: str) -> str:
        return self.ports.get(name, name)

    def _through_bridge(self, bridge: str, vid: int, interface: str) -> Attachment | str:
        tagged: list[str] = []
        untagged: list[str] = []
        for row in self.bridge_vlans:
            if row.get("bridge") == bridge and vid in _vlan_ids(row.get("vlan-ids", "")):
                if row.get("disabled") == "yes":
                    continue
                tagged += row.get("tagged", "").split(",")
                untagged += row.get("untagged", "").split(",")
        for row in self.members:
            if row.get("bridge") == bridge and row.get("pvid") == str(vid):
                untagged.append(row.get("interface", ""))
        reason = f"no port carries VLAN {vid} for {interface}"
        enslaved = {m.get("interface") for m in self.members if m.get("disabled") != "yes"}
        for names, tag in ((untagged, None), (tagged, vid)):
            for member in dict.fromkeys(names):
                if not member or member in self.bridges or member not in enslaved:
                    continue
                below = self.attach(member)
                if isinstance(below, str):
                    reason = below
                elif tag is None:
                    return below
                elif below.vlan is None:
                    return Attachment(below.ports, tag)
        return reason


def _is_port(name: str) -> bool:
    return re.fullmatch(r"(ether|sfp|qsfp|combo)[a-z0-9-]*\d", name) is not None


@dataclass(frozen=True)
class End:
    router: str
    interface: str
    address: str
    attachment: Attachment


@dataclass(frozen=True)
class Link:
    name: str
    a: End
    b: End

    @property
    def ends(self) -> tuple[End, End]:
        return (self.a, self.b)


@dataclass(frozen=True)
class Skipped:
    """A point-to-point address the lab has no link for, and why."""

    router: str
    interface: str
    address: str
    reason: str
    outside: str | None = None  # the far router, when it was simply not chosen


@dataclass
class Topology:
    links: list[Link]
    skipped: list[Skipped]


@dataclass(frozen=True)
class _Address:
    router: str
    interface: str
    ip: str
    peer: str


def _point_to_point(cfg: RouterConfig) -> Iterable[_Address]:
    for row in cfg.addresses:
        if row.get("disabled") == "yes":
            continue
        try:
            iface = ipaddress.IPv4Interface(row.get("address", ""))
        except ValueError:
            continue
        length, ip = iface.network.prefixlen, str(iface.ip)
        if length in (30, 31):
            others = [str(h) for h in iface.network.hosts() if str(h) != ip]
            peer = others[0] if len(others) == 1 else ""
        elif length == 32:
            peer = row.get("network", ip)
        else:
            continue
        if peer and peer != ip:
            yield _Address(cfg.name, row.get("interface", ""), ip, peer)


def build(chosen: Iterable[RouterConfig], everyone: Mapping[str, RouterConfig]) -> Topology:
    """Links among ``chosen``; ``everyone`` lets a missing far end be named."""

    selected = list(chosen)
    owners: dict[str, list[_Address]] = defaultdict(list)
    for cfg in everyone.values():
        for item in _point_to_point(cfg):
            owners[item.ip].append(item)
    names = {cfg.name for cfg in selected}
    links: list[Link] = []
    skipped: list[Skipped] = []
    done: set[frozenset[str]] = set()
    used: dict[tuple[str, str, int | None], str] = {}

    def skip(item: _Address, reason: str, outside: str | None = None) -> None:
        skipped.append(Skipped(item.router, item.interface, item.ip, reason, outside))

    for cfg in selected:
        for item in _point_to_point(cfg):
            key = frozenset((item.ip, item.peer))
            if key in done:
                continue
            far = [o for o in owners.get(item.peer, []) if o.router != item.router]
            far = [o for o in far if o.peer == item.ip] or far
            if not far:
                skip(item, f"no backup has the far end {item.peer}")
                continue
            inside = [o for o in far if o.router in names]
            if not inside:
                skip(item, f"{far[0].router} is not in the lab", far[0].router)
                continue
            if len(inside) > 1:
                skip(item, f"{item.peer} is on more than one router")
                continue
            done.add(key)
            other = inside[0]
            here = cfg.attach(item.interface)
            there = everyone[other.router].attach(other.interface)
            if isinstance(here, str):
                skip(item, here)
                continue
            if isinstance(there, str):
                skip(other, there)
                continue
            name = f"{item.router}--{other.router}"
            taken = sum(1 for link in links if link.name.split("#")[0] == name)
            if taken:
                name = f"{name}#{taken + 1}"
            ends = ((item.router, here), (other.router, there))
            slots = [(r, p, at.vlan) for r, at in ends for p in at.ports]
            clash = next((used[s] for s in slots if s in used), None)
            if clash:
                skip(item, f"shares its port and VLAN with {clash}")
                continue
            used.update(dict.fromkeys(slots, name))
            links.append(
                Link(
                    name,
                    End(item.router, item.interface, item.ip, here),
                    End(other.router, other.interface, other.ip, there),
                )
            )
    return Topology(links, skipped)
