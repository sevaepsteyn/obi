"""What the UniFi controller knows beyond health (feature 167); strictly read-only.

Traffic, wifi clients and radio load per access point, the upstream switch port of every device, and
switch ports with what hangs on them. The official integration API has no ports and no SSIDs, so
this reads the controller's own ``stat/device``, which accepts the same API key. That carries
credentials too, so only the fields named here are taken. 
Who the clients are, history and events: ``unifi_query``.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from obi.core.audit import record_device_command
from obi.core.config import UnifiNetworkSettings
from obi.core.drivers.unifi_common import (
    UnifiError,
    _csrf_from_token,
    _first_str,
    _http_error,
    _is_reachable,
    _norm_mac,
    _to_float,
    _to_int,
    _unwrap,
    site_selected,
)
from obi.core.filter import name_matches
from obi.core.models import SourceOutcome

#: ``(path, seconds, body)`` → the parsed answer; a body makes it a POST. Injectable for tests.
Get = Callable[[str, float, Any], Any]
BANDS = {"ng": "2.4", "na": "5", "6e": "6"}


@dataclass(frozen=True)
class Radio:
    band: str
    channel: int | None
    width_mhz: int | None
    clients: int
    busy_pct: int | None  # airtime in use on the channel, by anybody
    retries_pct: float | None


@dataclass(frozen=True)
class Uplink:
    """Where a device is plugged in; for an offline one, where it last was."""

    wired: bool
    to: str | None  # the switch's (or mesh parent's) name, or its address when unlisted
    port: str | None
    speed_mbps: int | None


@dataclass(frozen=True)
class Port:
    number: int
    name: str
    up: bool
    speed_mbps: int | None
    poe_watts: float | None
    is_uplink: bool
    to_device_bps: int | None  # out of this port
    from_device_bps: int | None  # into this port
    errors: int  # since the switch started, both ways
    dropped: int
    device: str | None  # the UniFi device or LLDP neighbour on it (last known when down)


@dataclass(frozen=True)
class Detail:
    name: str
    site: str
    kind: str  # ap, switch or other
    online: bool
    address: str | None
    version: str | None
    uptime_seconds: int | None
    clients: int | None  # wifi clients; None on a switch
    model: str | None
    mac: str | None
    cpu_pct: float | None
    memory_pct: float | None
    experience_pct: int | None  # the controller's own score
    down_bps: int | None  # towards the device and its clients
    up_bps: int | None
    down_bytes: int | None  # since it started
    up_bytes: int | None
    uplink: Uplink | None
    radios: list[Radio] = field(default_factory=list)
    networks: dict[str, int] = field(default_factory=dict)  # wifi name → clients
    ports: list[Port] = field(default_factory=list)


@dataclass
class DetailReport:
    outcome: SourceOutcome
    devices: list[Detail] = field(default_factory=list)
    detail: str | None = None

    def to_dicts(self) -> list[dict[str, Any]]:
        return [asdict(device) for device in self.devices]


def _bps(raw: object) -> int | None:
    value = _to_float(raw)
    return None if value is None else round(value * 8)


def _neighbours(raw: dict[str, Any], port: int | None) -> list[dict[str, Any]]:
    table = _unwrap(raw.get("lldp_table"))
    return [n for n in table if port and _to_int(n.get("local_port_idx")) == port]


def _ipv4(neighbours: Iterable[dict[str, Any]]) -> str | None:
    for neighbour in neighbours:
        for address in neighbour.get("mgmt_ips") or []:
            if ":" not in str(address):
                return str(address)
    return None


def _uplink(raw: dict[str, Any], names: dict[str, str]) -> Uplink | None:
    now, last = raw.get("uplink"), raw.get("last_uplink")
    now = now if isinstance(now, dict) else {}
    link = {**(last if isinstance(last, dict) else {}), **now}
    mac = _norm_mac(link.get("uplink_mac"))
    if mac is None:
        return None
    port = _first_str(link.get("uplink_remote_port"))
    near = _neighbours(raw, _to_int(link.get("port_idx")))
    if port is None and near:
        port = ", ".join(dict.fromkeys(str(n["port_id"]) for n in near if n.get("port_id"))) or None
    return Uplink(
        wired=link.get("type") != "wireless",
        to=names.get(mac) or _first_str(link.get("uplink_device_name"), _ipv4(near))
        or f"a device this controller does not list ({link['uplink_mac']})",
        port=port,
        speed_mbps=_to_int(link.get("speed")) or None,
    )  # fmt: skip


def _radios(raw: dict[str, Any]) -> list[Radio]:
    return [
        Radio(
            band=BANDS.get(str(r.get("radio")), str(r.get("radio"))),
            channel=_to_int(r.get("channel")) or None,
            width_mhz=_to_int(r.get("bw")),
            clients=_to_int(r.get("num_sta")) or 0,
            busy_pct=_to_int(r.get("cu_total")),
            retries_pct=_to_float(r.get("tx_retries_pct")),
        )
        for r in _unwrap(raw.get("radio_table_stats"))
    ]


def _ports(raw: dict[str, Any], names: dict[str, str]) -> list[Port]:
    table = _unwrap(raw.get("port_table"))
    # Between its own reports a switch gives 0 for every port. That is "not reported", not idle.
    rated = any(p.get("tx_bytes-r") or p.get("rx_bytes-r") for p in table)
    ports = []
    for p in table:
        number = _to_int(p.get("port_idx"))
        if number is None:
            continue
        last = p.get("last_connection")
        mac = _norm_mac(last.get("mac")) if isinstance(last, dict) else None
        near = _neighbours(raw, number)
        up = bool(p.get("up"))
        ports.append(
            Port(
                number=number,
                name=_first_str(p.get("name")) or f"Port {number}",
                up=up,
                speed_mbps=(_to_int(p.get("speed")) or None) if up else None,
                poe_watts=(_to_float(p.get("poe_power")) if p.get("poe_enable") else None) or None,
                is_uplink=bool(p.get("is_uplink")),
                to_device_bps=_bps(p.get("tx_bytes-r")) if up and rated else None,
                from_device_bps=_bps(p.get("rx_bytes-r")) if up and rated else None,
                errors=(_to_int(p.get("tx_errors")) or 0) + (_to_int(p.get("rx_errors")) or 0),
                dropped=(_to_int(p.get("tx_dropped")) or 0) + (_to_int(p.get("rx_dropped")) or 0),
                device=names.get(mac or "") or _ipv4(near),
            )
        )
    return ports


def parse_device(raw: dict[str, Any], site: str, names: dict[str, str]) -> Detail:
    """One ``stat/device`` entry. ``names`` maps every UniFi device's MAC to its name."""

    online = _is_reachable(raw.get("state"))
    kind = {"uap": "ap", "usw": "switch"}.get(str(raw.get("type")), "other")
    link = raw.get("uplink")
    link = link if online and isinstance(link, dict) else {}
    down, up = _bps(link.get("rx_bytes-r")), _bps(link.get("tx_bytes-r"))
    if kind == "switch" and not down and not up:
        down = up = None  # see _ports
    system = raw.get("system-stats")
    stats = system if online and isinstance(system, dict) else {}
    score = _to_int(raw.get("satisfaction"))
    networks: dict[str, int] = {}
    for vap in _unwrap(raw.get("vap_table")) if online else []:
        if vap.get("essid"):
            name = str(vap["essid"])
            networks[name] = networks.get(name, 0) + (_to_int(vap.get("num_sta")) or 0)
    return Detail(
        name=_first_str(raw.get("name"), raw.get("ip"), raw.get("mac")) or "unnamed",
        site=site,
        kind=kind,
        online=online,
        address=_first_str(raw.get("ip")),
        version=_first_str(raw.get("version")),
        uptime_seconds=_to_int(raw.get("uptime")) if online else None,
        clients=(_to_int(raw.get("num_sta")) or 0) if online and kind != "switch" else None,
        model=_first_str(raw.get("model")),
        mac=_first_str(raw.get("mac")),
        cpu_pct=_to_float(stats.get("cpu")),
        memory_pct=_to_float(stats.get("mem")),
        experience_pct=score if online and score is not None and score >= 0 else None,
        down_bps=down,
        up_bps=up,
        down_bytes=_to_int(link.get("rx_bytes")),
        up_bytes=_to_int(link.get("tx_bytes")),
        uplink=_uplink(raw, names),
        radios=_radios(raw) if online else [],
        networks=networks,
        ports=_ports(raw, names) if online else [],
    )


class UnifiApi:
    """The controller's own API, with whichever credential the operator configured."""

    def __init__(self, settings: UnifiNetworkSettings, *, get: Get | None = None) -> None:
        self._settings = settings
        self.get: Get = get or self._http

    def _http(self, path: str, seconds: float, body: Any = None) -> Any:
        headers = {"Accept": "application/json"}
        if self._settings.api_key is not None:
            headers["X-API-KEY"] = self._settings.api_key.reveal()
        elif self._settings.token is not None:
            token = self._settings.token.reveal()
            headers["Cookie"] = f"TOKEN={token}"
            if csrf := _csrf_from_token(token):
                headers["X-CSRF-Token"] = csrf
        url = f"{self._settings.base_url}/proxy/network{path}"
        try:
            with httpx.Client(verify=self._settings.verify_tls, timeout=seconds) as client:
                if body is None:
                    response = client.get(url, headers=headers)
                else:
                    response = client.post(url, headers=headers, json=body)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as exc:
            raise _http_error(exc, seconds, "controller API") from exc
        except ValueError as exc:
            raise UnifiError(SourceOutcome.UNREACHABLE, "the controller sent no JSON") from exc

    def sites(self, seconds: float) -> list[tuple[str, str]]:
        """The selected sites, as (label, name in the API's paths)."""

        return [
            (_first_str(site.get("desc"), site["name"]) or "", str(site["name"]))
            for site in _unwrap(self.get("/api/self/sites", seconds, None), "data")
            if site.get("name")
            and site_selected(
                [site.get("name"), site.get("desc"), site.get("_id")], self._settings.sites
            )
        ]

    def record(
        self, what: str, started: float, *, items: int, error: str | None = None
    ) -> None:
        record_device_command(
            urlparse(self._settings.base_url).netloc or self._settings.base_url,
            "http",
            f"UniFi controller API: {what}",
            response_items=items,
            duration_ms=(time.monotonic() - started) * 1000.0,
            outcome="error" if error else "ok",
            error=error,
        )


class UnifiDetailReader:
    """Reads ``stat/device`` of every selected site. Total: a failure is an outcome."""

    def __init__(self, settings: UnifiNetworkSettings, *, get: Get | None = None) -> None:
        self._api = UnifiApi(settings, get=get)

    def read(self, *, name_filter: str | None = None, timeout: float = 15.0) -> DetailReport:
        started = time.monotonic()

        def left() -> float:
            return max(0.5, timeout - (time.monotonic() - started))

        report = DetailReport(SourceOutcome.REACHABLE)
        found: list[tuple[str, dict[str, Any]]] = []
        failed: list[tuple[str, UnifiError]] = []
        try:
            sites = self._api.sites(left())
            for label, site in sites:
                try:
                    answer = self._api.get(f"/api/s/{site}/stat/device", left(), None)
                    found += [(label, raw) for raw in _unwrap(answer, "data")]
                except UnifiError as exc:
                    failed.append((label, exc))
            if failed and len(failed) == len(sites):
                raise failed[0][1]
        except UnifiError as exc:
            report.outcome, report.detail = exc.outcome, exc.detail
        if failed and report.outcome is SourceOutcome.REACHABLE:
            report.detail = "not read: " + ", ".join(f"{s} ({e.detail})" for s, e in failed)
        names = {
            mac: str(raw["name"]) for _, raw in found if (mac := _norm_mac(raw.get("mac")))
            and raw.get("name")
        }  # fmt: skip
        if report.outcome is SourceOutcome.REACHABLE:
            devices = [parse_device(raw, site, names) for site, raw in found]
            report.devices = sorted(
                (d for d in devices if name_matches(d.name, name_filter)),
                key=lambda d: (d.site, not d.online, d.kind != "switch", d.name),
            )
        self._api.record("devices", started, items=len(found), error=report.detail)
        return report


# --- text for chat, MCP and the command --------------------------------------------------------


def rate(bps: int | None) -> str:
    if bps is None:
        return "not reported"
    return f"{bps / 1e6:.1f} Mbps" if bps >= 1e6 else f"{bps / 1e3:.0f} kbps"


def _pct(value: float | None) -> str:
    return "?" if value is None else f"{value:g}%"


def uptime_text(seconds: int | None) -> str:
    if seconds is None:
        return "?"
    days, rest = divmod(seconds, 86400)
    return f"{days}d{rest // 3600}h" if days else f"{rest // 3600}h{rest % 3600 // 60}m"


def _volume(count: int | None) -> str:
    return "?" if count is None else f"{count / 1e9:.1f} GB"


def describe_uplink(device: Detail) -> str:
    link = device.uplink
    if link is None:
        return "uplink unknown"
    port = f" port {link.port}" if link.port else " (port not reported)" if link.wired else ""
    how = "" if link.wired else "over wifi (mesh) to "
    speed = f" at {link.speed_mbps} Mbps" if link.speed_mbps and device.online else ""
    return f"{'uplink' if device.online else 'last seen on'}: {how}{link.to}{port}{speed}"


def _describe(device: Detail) -> list[str]:
    label = {"ap": "access point", "switch": "switch"}.get(device.kind, "device")
    head = f"- {device.name} ({label}{f' at {device.address}' if device.address else ''})"
    if device.clients is not None:
        head += f": {device.clients} wifi clients"
    lines = [
        head,
        f"  traffic now: down {rate(device.down_bps)}, up {rate(device.up_bps)}; since it started: "
        f"down {_volume(device.down_bytes)}, up {_volume(device.up_bytes)}",
        f"  {describe_uplink(device)}",
    ]
    health = [
        f"up {uptime_text(device.uptime_seconds)}",
        f"firmware {device.version or '?'}",
        f"model {device.model or '?'}",
        f"MAC {device.mac or '?'}",
        f"CPU {_pct(device.cpu_pct)}",
        f"memory {_pct(device.memory_pct)}",
        f"experience {_pct(device.experience_pct)}",
    ]
    lines.append("  " + ", ".join(health))
    for r in device.radios:
        busy = "?" if r.busy_pct is None else r.busy_pct
        retries = "?" if r.retries_pct is None else f"{r.retries_pct:g}"
        lines.append(
            f"  {r.band} GHz: channel {r.channel or '?'} ({r.width_mhz or '?'} MHz), "
            f"{r.clients} clients, channel {busy}% busy, {retries}% retries"
        )
    if device.networks:
        counts = ", ".join(f"{name} {count}" for name, count in device.networks.items())
        lines.append(f"  wifi networks: {counts}")
    for p in device.ports:
        if not p.up:
            if p.device and not p.is_uplink:
                lines.append(f"  port {p.number}: down; last had {p.device}")
            continue
        parts = [f"up at {p.speed_mbps or '?'} Mbps"]
        if p.is_uplink:
            parts.append("this switch's own uplink")
        if p.device:
            parts.append(p.device)
        if p.poe_watts:
            parts.append(f"PoE {p.poe_watts:g} W")
        if p.to_device_bps is not None:
            parts.append(f"out {rate(p.to_device_bps)}, in {rate(p.from_device_bps)}")
        if p.errors or p.dropped:
            parts.append(f"{p.errors} errors, {p.dropped} dropped")
        lines.append(f"  port {p.number}: " + ", ".join(parts))
    return lines


def render_detail(report: DetailReport) -> str:
    """Online devices in full; offline ones in a line each with their last known port."""

    lines = [f"PARTIAL: {report.detail}"] if report.detail else []
    for site in dict.fromkeys(d.site for d in report.devices):
        here = [d for d in report.devices if d.site == site]
        on = [d for d in here if d.online]
        off = [d for d in here if not d.online]
        clients = sum(d.clients or 0 for d in on)
        lines.append(f"SITE {site}: {clients} wifi clients; {len(on)} online, {len(off)} offline")
        for device in on:
            lines += _describe(device)
        lines += [f"- OFFLINE {d.name}; {describe_uplink(d)}" for d in off]
    return "\n".join(lines)
