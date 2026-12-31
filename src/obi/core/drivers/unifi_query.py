"""Questions to the UniFi controller about clients, history, events and the air (feature 167).

Read-only: the event log is asked with a POST because the controller takes its filter that way, as
in feature 016. Each kind names the fields it takes, so wifi passwords and keys never pass through.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any

from obi.core.config import UnifiNetworkSettings
from obi.core.drivers.unifi_common import (
    UnifiError,
    _first_str,
    _norm_mac,
    _to_float,
    _to_int,
    _unwrap,
    render_unifi_message,
)
from obi.core.drivers.unifi_detail import BANDS, Get, UnifiApi, _bps, rate
from obi.core.models import SourceOutcome

KINDS = {
    "clients": "wifi and wired clients connected now",
    "past_clients": "clients seen in the window, connected or not",
    "radio_history": "per access point radio over the window: traffic, load, signal, retries",
    "connection_problems": "clients that failed to join in the window, and at which step",
    "events": "the controller's event log: joins, roams, devices lost, changes",
    "networks": "wifi networks and the VLANs and subnets behind them",
    "neighbours": "other access points heard on the air, strongest first",
}
MAX_HOURS, MAX_ROWS = 168, 200
_EVENT_CATEGORIES = [
    "SECURITY", "UNIFI_DEVICES", "SOFTWARE_UPDATES", "VPN", "POWER", "UNIFI_ETHERNET_PORTS",
    "CLIENT_DEVICES", "AUDIT", "INTERNET_AND_WAN", "UNKNOWN",
]  # fmt: skip


@dataclass
class QueryReport:
    outcome: SourceOutcome
    lines: list[str] = field(default_factory=list)
    matched: int = 0
    detail: str | None = None


@dataclass(frozen=True)
class _Ask:
    get: Get
    site: str
    start_ms: int
    end_ms: int
    contains: str
    limit: int
    left: Callable[[], float]
    when: Callable[[float], str]

    def rows(self, path: str, body: Any = None, *keys: str) -> list[dict[str, Any]]:
        return _unwrap(self.get(path, self.left(), body), "data", *keys)

    def device_names(self) -> dict[str | None, str]:
        devices = self.rows(f"/api/s/{self.site}/stat/device")
        return {_norm_mac(d.get("mac")): str(d.get("name") or d.get("mac")) for d in devices}

    @property
    def window(self) -> str:
        return f"start={self.start_ms}&end={self.end_ms}"


def _num(value: object, unit: str = "") -> str:
    number = _to_float(value)
    return "?" if number is None else f"{number:.0f}{unit}"


def _size(value: object) -> str:
    count = _to_float(value) or 0.0
    return f"{count / 1e9:.1f} GB" if count >= 1e9 else f"{count / 1e6:.1f} MB"


def _age(seconds: int) -> str:
    days, rest = divmod(max(0, seconds), 86400)
    hours, minutes = rest // 3600, rest % 3600 // 60
    return f"{days}d{hours}h" if days else f"{hours}h{minutes}m" if hours else f"{minutes}m"


def _who(raw: dict[str, Any]) -> str:
    name = _first_str(raw.get("display_name"), raw.get("name"), raw.get("hostname")) or "unnamed"
    facts = [raw.get("ip") or raw.get("last_ip"), raw.get("mac"), raw.get("oui")]
    return f"{name} ({', '.join(str(f) for f in facts if f)})"


def _clients(ask: _Ask) -> list[str]:
    found = ask.rows(f"/v2/api/site/{ask.site}/clients/active?includeTrafficUsage=true")
    found.sort(
        key=lambda c: (_to_float(c.get("tx_bytes-r")) or 0) + (_to_float(c.get("rx_bytes-r")) or 0),
        reverse=True,
    )
    lines = []
    for c in found:
        if c.get("is_wired"):
            place = f"wired to {c.get('last_uplink_name') or '?'}"
        else:
            band = BANDS.get(str(c.get("radio")), "?")
            place = (
                f"on {c.get('last_uplink_name') or '?'}, wifi '{c.get('essid')}', "
                f"{band} GHz channel {c.get('channel')}, signal {_num(c.get('signal'), ' dBm')}, "
                f"retries {_num(c.get('wifi_tx_retries_percentage'), '%')}, link rate "
                f"{(_to_float(c.get('tx_rate')) or 0) / 1000:.0f}/"
                f"{(_to_float(c.get('rx_rate')) or 0) / 1000:.0f} Mbps, "
                f"experience {_num(c.get('wifi_experience_score'), '%')}"
            )
        marks = "".join(f" [{m}]" for m in ("guest", "blocked") if c.get(f"is_{m}") or c.get(m))
        down, up = rate(_bps(c.get("tx_bytes-r"))), rate(_bps(c.get("rx_bytes-r")))
        lines.append(
            f"{_who(c)}{marks}: {place}; now down {down}, up {up}; "
            f"this session down {_size(c.get('tx_bytes'))}, up {_size(c.get('rx_bytes'))}; "
            f"connected {_age(_to_int(c.get('uptime')) or 0)}"
        )
    return lines


def _past_clients(ask: _Ask) -> list[str]:
    hours = max(1, round((time.time() * 1000 - ask.start_ms) / 3_600_000))
    found = ask.rows(f"/v2/api/site/{ask.site}/clients/history?withinHours={hours}")
    found = [c for c in found if (_to_int(c.get("last_seen")) or 0) * 1000 <= ask.end_ms + 60_000]
    found.sort(key=lambda c: _to_int(c.get("last_seen")) or 0, reverse=True)
    return [
        f"{_who(c)}: last seen {ask.when(_to_int(c.get('last_seen')) or 0)} on "
        f"{c.get('last_uplink_name') or '?'}; "
        f"first seen {ask.when(_to_int(c.get('first_seen')) or 0)}"
        f"{'; blocked' if c.get('blocked') else ''}"
        for c in found
    ]


def _radio_history(ask: _Ask) -> list[str]:
    devices = ask.rows(f"/api/s/{ask.site}/stat/device")
    names = {_norm_mac(d.get("mac")): d.get("name") for d in devices}
    bands = {
        (_norm_mac(d.get("mac")), r.get("name")): BANDS.get(str(r.get("radio")), "?")
        for d in devices for r in _unwrap(d.get("radio_table"))
    }  # fmt: skip
    path = f"/v2/api/site/{ask.site}/wifi-stats/radios?{ask.window}"
    found = ask.rows(path, None, "radio_details")
    found.sort(key=lambda r: _to_float(r.get("bytes")) or 0, reverse=True)
    lines = []
    for r in found:
        mac = _norm_mac(r.get("device_mac"))
        band = bands.get((mac, r.get("radio_name")))
        lines.append(
            f"{names.get(mac) or r.get('device_mac')}, "
            f"{f'{band} GHz' if band else r.get('radio_name')}: {_size(r.get('bytes'))} both ways, "
            f"channel {_num(r.get('utilization_avg'), '%')} busy on average, interference "
            f"{_num(r.get('interference_avg'), '%')}, retries "
            f"{_num(r.get('tx_retries_percentage'), '%')}, clients' average signal "
            f"{_num(r.get('client_signal_avg'), ' dBm')}"
        )
    return lines


def _connection_problems(ask: _Ask) -> list[str]:
    names = ask.device_names()
    path = f"/v2/api/site/{ask.site}/wifi-connectivity?{ask.window}"
    found = [g for g in ask.rows(path, None, "event_groups") if g.get("failure_stage")]
    found = [g for g in found if str(g["failure_stage"]).upper() not in ("NONE", "SUCCESS")]
    found.sort(key=lambda g: _to_int(g.get("start_time")) or 0, reverse=True)
    lines = []
    for g in found:
        client = g.get("client")
        aps = [names.get(_norm_mac(m)) or str(m) for m in g.get("ap_macs") or []]
        lines.append(
            f"{ask.when((_to_int(g.get('start_time')) or 0) / 1000)} "
            f"{_who(client if isinstance(client, dict) else {})}: failed at "
            f"{str(g['failure_stage']).lower().replace('_', ' ')} on {', '.join(aps) or '?'}"
        )
    return lines


def _events(ask: _Ask) -> list[str]:
    lines: list[str] = []
    for page in range(10):  # 1,000 events: enough to find a match, bounded in time
        body = {
            "severities": ["LOW", "MEDIUM", "HIGH", "VERY_HIGH"], "categories": _EVENT_CATEGORIES,
            "timestampFrom": ask.start_ms, "timestampTo": ask.end_ms,
            "pageNumber": page, "pageSize": 100,
        }  # fmt: skip
        found = ask.rows(f"/v2/api/site/{ask.site}/system-log/all", body)
        for e in found:
            line = (
                f"{ask.when((_to_int(e.get('timestamp')) or 0) / 1000)} "
                f"[{str(e.get('severity')).lower()}] {render_unifi_message(e)}"
            )
            if ask.contains in line.lower():
                lines.append(line)
        if len(found) < 100 or len(lines) > ask.limit:
            break
    return lines


def _networks(ask: _Ask) -> list[str]:
    nets = {n.get("_id"): n for n in ask.rows(f"/api/s/{ask.site}/rest/networkconf")}
    lines = []
    for w in ask.rows(f"/api/s/{ask.site}/rest/wlanconf"):
        net = nets.get(w.get("networkconf_id")) or {}
        facts = [
            "on" if w.get("enabled") else "OFF",
            "open, no password" if w.get("security") == "open"
            else f"security {w.get('security')} {w.get('wpa_mode') or ''}".strip(),
            f"bands {', '.join(w.get('wlan_bands') or []) or w.get('wlan_band')}",
            f"network '{net.get('name')}'" if net else "",
            "guest" if w.get("is_guest") else "",
            "hidden" if w.get("hide_ssid") else "",
            "clients kept apart" if w.get("l2_isolation") else "",
        ]  # fmt: skip
        lines.append(f"wifi '{w.get('name')}': " + ", ".join(f for f in facts if f))
    for n in nets.values():
        vlan = f"VLAN {n['vlan']}" if n.get("vlan_enabled") and n.get("vlan") else "untagged"
        lines.append(
            f"network '{n.get('name')}': {n.get('purpose')}, {vlan}, "
            f"subnet in the controller {n.get('ip_subnet') or 'not set'}"
        )
    return lines


def _neighbours(ask: _Ask) -> list[str]:
    names = ask.device_names()
    found = ask.rows(f"/api/s/{ask.site}/stat/rogueap")
    found.sort(key=lambda r: _to_float(r.get("signal")) or -999, reverse=True)
    return [
        f"'{r.get('essid') or '(hidden)'}' {r.get('bssid')} ({r.get('oui') or 'unknown maker'}): "
        f"{BANDS.get(str(r.get('radio')), r.get('band'))} GHz channel {r.get('channel')} "
        f"({r.get('bw')} MHz), {_num(r.get('signal'), ' dBm')} at "
        f"{names.get(_norm_mac(r.get('ap_mac'))) or r.get('ap_mac')}, "
        f"{r.get('security')}, heard {ask.when(_to_int(r.get('last_seen')) or 0)}"
        for r in found
    ]


_READ: dict[str, Callable[[_Ask], list[str]]] = {
    "clients": _clients, "past_clients": _past_clients, "radio_history": _radio_history,
    "connection_problems": _connection_problems, "events": _events, "networks": _networks,
    "neighbours": _neighbours,
}  # fmt: skip


def query(
    settings: UnifiNetworkSettings,
    kind: str,
    *,
    tz: tzinfo,
    contains: str = "",
    hours: float = 24.0,
    hours_ago: float = 0.0,
    limit: int = 50,
    get: Get | None = None,
    now: float | None = None,
) -> QueryReport:
    """One question, all selected sites. Total: a failure is an outcome."""

    if kind not in _READ:
        return QueryReport(SourceOutcome.REACHABLE, detail=f"ask for one of: {', '.join(KINDS)}")
    started = time.monotonic()
    api = UnifiApi(settings, get=get)
    end = (now or time.time()) - max(0.0, hours_ago) * 3600
    start = end - min(max(hours, 0.1), MAX_HOURS) * 3600
    limit = min(max(limit, 1), MAX_ROWS)
    needle = contains.strip().lower()

    def left() -> float:
        return max(0.5, settings.timeout - (time.monotonic() - started))

    def when(seconds: float) -> str:
        return datetime.fromtimestamp(seconds, tz).strftime("%a %m-%d %H:%M") if seconds else "?"

    report = QueryReport(SourceOutcome.REACHABLE)
    failed: list[str] = []
    found = 0
    try:
        sites = api.sites(left())
        for label, site in sites:
            ask = _Ask(
                api.get, site, int(start * 1000), int(end * 1000), needle, limit, left, when
            )
            try:
                lines = [line for line in _READ[kind](ask) if needle in line.lower()]
            except UnifiError as exc:
                failed.append(f"{label} ({exc.detail})")
                if len(failed) == len(sites):
                    raise
                continue
            found += len(lines)
            if not lines:
                continue
            count = str(len(lines))
            if len(lines) > limit:
                count = f"{limit} shown of {'at least ' if kind == 'events' else ''}{count}"
            report.lines.append(f"SITE {label}: {count}")
            report.lines += [f"- {line}" for line in lines[:limit]]
    except UnifiError as exc:
        return QueryReport(exc.outcome, detail=exc.detail)
    finally:
        api.record(f"query {kind}", started, items=found)
    report.matched = found
    report.detail = "not read: " + ", ".join(failed) if failed else None
    return report
