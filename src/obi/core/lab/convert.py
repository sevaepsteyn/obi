"""Turn a config backup into commands a virtual router accepts (feature 157). Pure.

The lab renames the virtual ports to the hardware's port names first, so the backup loads almost
unedited. What a virtual router has no hardware for is left out, always with a reason.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from obi.core.lab.topology import RouterConfig, config_lines

#: The lab's own management card on every router.
MGMT = "lab-mgmt"


def _range(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{n}" for n in range(1, count + 1)]


#: Hardware ports by model; anything else falls back to the ports the config names.
_MODEL_PORTS = {
    "CCR2004-1G-12S+2XS": ["ether1", *_range("sfp-sfpplus", 12), "sfp28-1", "sfp28-2"],
    "RB5009UPr+S+": [*_range("ether", 8), "sfp-sfpplus1"],
    "CRS318-16P-2S+": [*_range("ether", 16), "sfp-sfpplus1", "sfp-sfpplus2"],
}

_LEFT_OUT = (
    ("/interface ethernet switch", "switch chip"),
    ("/interface ethernet poe", "PoE"),
    ("/interface wireless", "radio hardware"),
    ("/interface wifi", "radio hardware"),
    ("/interface lte", "LTE hardware"),
    ("/system routerboard", "board firmware"),
    ("/system package update", "upgrades"),
    ("/system health", "board sensors"),
    ("/port ", "serial port"),
    ("/user", "accounts"),
    ("/ip service set www ", "the lab's own management"),
    ("/ip service set ssh ", "the lab's own management"),
    ("/ip cloud", "vendor cloud"),
)
_HARDWARE_VALUE_RE = re.compile(
    r"\s(?:poe-[a-z-]+|sfp-[a-z-]+|combo-mode|fec-mode|cable-settings)=(?:\"[^\"]*\"|\S+)"
)
_ETHERNET_RE = re.compile(r"^/interface ethernet set \[ *find default-name=(\S+) *\]\s*(.*)$")
_NATURAL_RE = re.compile(r"\d+")


@dataclass
class Conversion:
    ports: list[str]  # hardware names, in the order of the lab's cards after management
    bonded: list[str] = field(default_factory=list)  # those that belong to a bond
    commands: list[str] = field(default_factory=list)
    left_out: list[tuple[str, str]] = field(default_factory=list)  # (line, reason)
    adapted: list[tuple[str, str]] = field(default_factory=list)


def _order(port: str) -> tuple[bool, str, list[int]]:
    # Copper first and ascending: while renaming, card etherN+1 takes the name etherN, which the
    # previous rename has just freed.
    digits = [int(n) for n in _NATURAL_RE.findall(port)]
    return (not port.startswith("ether"), _NATURAL_RE.sub("", port), digits)


def hardware_ports(cfg: RouterConfig) -> list[str]:
    known = _MODEL_PORTS.get(cfg.model or "", [])
    return sorted({*known, *cfg.ports.values()}, key=_order)


def convert(cfg: RouterConfig) -> Conversion:
    slaves = {cfg.ports.get(name, name) for names in cfg.bonds.values() for name in names}
    ports = hardware_ports(cfg)
    result = Conversion(ports=ports, bonded=[port for port in ports if port in slaves])
    for line in config_lines(cfg.text):
        reason = next((why for prefix, why in _LEFT_OUT if line.startswith(prefix)), None)
        if reason:
            result.left_out.append((line, reason))
            continue
        match = _ETHERNET_RE.match(line)
        if match:
            rest = _HARDWARE_VALUE_RE.sub("", " " + match.group(2)).strip()
            if rest != match.group(2).strip():
                result.adapted.append((line, "PoE and optic settings removed"))
            if rest:
                target = f"[ find name={match.group(1)} ]"
                result.commands.append(f"/interface ethernet set {target} {rest}")
            continue
        if line.startswith("/interface bonding add") and "mode=802.3ad" in line:
            line = line.replace("mode=802.3ad", "mode=active-backup")
            line = re.sub(r"\s(?:transmit-hash-policy|lacp-[a-z-]+)=\S+", "", line)
            first = re.search(r"slaves=([^,\s]+)", line)
            if first:
                line += f" primary={first.group(1)}"
            result.adapted.append((line, "LACP to active-backup: the switch is not in the lab"))
        result.commands.append(line)
    return result


def prepare_commands(ports: list[str], password: str, bonded: Iterable[str] = ()) -> list[str]:
    """Run on a blank router before its config: port names, and management that config can't cut."""

    commands = [
        # Keep the address QEMU leases, but never a route: OSPF could announce it to the lab.
        "/ip dhcp-client set [ find ] add-default-route=no use-peer-dns=no use-peer-ntp=no",
        f"/interface ethernet set [ find default-name=ether1 ] name={MGMT}",
        f"/ip firewall filter add chain=input in-interface={MGMT} action=accept comment={MGMT}",
    ]
    commands += [
        f"/interface ethernet set [ find default-name=ether{n} ] name={port}"
        for n, port in enumerate(ports, start=2)
    ]
    # A virtual bond has no room beyond its ports' MTU, so a VLAN on it would shrink to 1496 and
    # OSPF would refuse the far end's 1500. Hardware has the room. Must precede the VLANs.
    commands += [f"/interface ethernet set [ find name={port} ] mtu=1520" for port in bonded]
    commands.append(f'/user set admin password="{password}"')
    return commands
