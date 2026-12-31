"""The public demo's wifi (feature 169): invented from nothing, unlike the rest of the demo.

The other boards are real data with every name replaced. Wifi detail is about people (who was near
which access point), so none of it is used. This is a made-up UniFi controller instead: it answers
in the controller's own format, and the real reader, queries and board turn that into what a
visitor sees. The example chats are written by hand around real tool output, and say so.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from obi.core.config import Secret, UnifiNetworkSettings
from obi.core.drivers.unifi_detail import Get, UnifiDetailReader, render_detail
from obi.core.drivers.unifi_query import query

SETTINGS = UnifiNetworkSettings(
    base_url="https://unifi.example.net", api_key=Secret("demo"), questions=True
)
NOTE = "invented example"
_CLIP = 2048


def _mac(n: int) -> str:
    return f"02:00:5e:10:{n >> 8:02x}:{n & 255:02x}"


def _radio(code: str, channel: int, width: int, clients: int, busy: int, retries: float) -> Any:
    return {"radio": code, "channel": channel, "bw": width, "num_sta": clients,
            "cu_total": busy, "tx_retries_pct": retries}  # fmt: skip


def _ap(
    n: int, name: str, address: str, *, on: tuple[int, int | None], mbps: tuple[float, float],
    radios: list[Any], days: int, cpu: float,
) -> dict[str, Any]:  # fmt: skip
    clients = sum(r["num_sta"] for r in radios)
    guests = clients // 3
    upstream, port = on
    return {
        "name": name, "type": "uap", "state": 1, "mac": _mac(n), "ip": address, "model": "U6-Pro",
        "version": "6.7.31", "uptime": days * 86400 + 11 * 3600, "num_sta": clients,
        "satisfaction": 99 - max(r["cu_total"] for r in radios) // 8,
        "system-stats": {"cpu": cpu, "mem": 41.5 + n % 7},
        "uplink": {
            "type": "wire" if port else "wireless", "port_idx": 1, "uplink_mac": _mac(upstream),
            "uplink_remote_port": port, "speed": 1000 if port else None,
            "rx_bytes-r": mbps[0] * 125_000, "tx_bytes-r": mbps[1] * 125_000,
            "rx_bytes": mbps[0] * days * 1.1e9, "tx_bytes": mbps[1] * days * 1.3e9,
        },
        "radio_table": [{"name": "wifi0", "radio": "ng"}, {"name": "wifi1", "radio": "na"}],
        "radio_table_stats": radios,
        "vap_table": [{"essid": "Example Valley", "num_sta": clients - guests},
                      {"essid": "Example Guests", "num_sta": guests}],
    }  # fmt: skip


def _switch(
    n: int, name: str, address: str, router: str, router_port: str, ports: dict[int, Any]
) -> dict[str, Any]:
    """``ports``: number → (device on it, PoE watts, Mbps out, Mbps in), or a device long gone."""

    table: list[dict[str, Any]] = []
    for number in range(1, 9):
        entry = ports.get(number)
        up = number == 1 or isinstance(entry, tuple)
        row: dict[str, Any] = {"port_idx": number, "name": f"Port {number}", "up": up,
                               "speed": 1000 if up else 0, "is_uplink": number == 1}  # fmt: skip
        if isinstance(entry, tuple):
            device, watts, out, into = entry
            row |= {"last_connection": {"mac": _mac(device)}, "poe_enable": True,
                    "poe_power": f"{watts}", "tx_bytes-r": out * 125_000,
                    "rx_bytes-r": into * 125_000}  # fmt: skip
        elif entry is not None:
            row["last_connection"] = {"mac": _mac(entry)}
        table.append(row)
    down = sum(p.get("tx_bytes-r", 0) for p in table)
    up_rate = sum(p.get("rx_bytes-r", 0) for p in table)
    table[0] |= {"tx_bytes-r": up_rate, "rx_bytes-r": down}
    return {
        "name": name, "type": "usw", "state": 1, "mac": _mac(n), "ip": address, "model": "USW-8",
        "version": "7.1.26", "uptime": 96 * 86400, "num_sta": 0, "satisfaction": 100,
        "system-stats": {"cpu": 12.4, "mem": 38.0},
        "uplink": {"type": "wire", "port_idx": 1, "uplink_mac": _mac(900 + n), "speed": 1000,
                   "rx_bytes-r": down, "tx_bytes-r": up_rate,
                   "rx_bytes": 3.1e12, "tx_bytes": 4.2e11},
        "lldp_table": [{"local_port_idx": 1, "port_id": router_port, "mgmt_ips": [router]}],
        "port_table": table,
    }  # fmt: skip


def _gone(n: int, name: str, switch: int, port: int) -> dict[str, Any]:
    return {"name": name, "type": "uap", "state": 0, "mac": _mac(n), "num_sta": 0,
            "last_uplink": {"type": "wire", "uplink_mac": _mac(switch), "port_idx": 1,
                            "uplink_remote_port": port}}  # fmt: skip


DEVICES: dict[str, list[dict[str, Any]]] = {
    "library": [
        _switch(1, "Library Switch", "172.20.4.2", "172.20.4.1", "ether5",
                {3: (11, 9.8, 41.3, 3.8), 4: (12, 8.1, 6.2, 1.1), 5: (13, 7.4, 2.4, 0.6), 7: 14}),
        _ap(11, "Reading Nook AP", "172.20.4.11", on=(1, 3), mbps=(41.3, 3.8), days=41, cpu=9.2,
            radios=[_radio("ng", 1, 20, 15, 78, 31.4), _radio("na", 36, 80, 9, 22, 6.1)]),
        _ap(12, "Front Desk AP", "172.20.4.12", on=(1, 4), mbps=(6.2, 1.1), days=41, cpu=4.0,
            radios=[_radio("ng", 1, 20, 7, 71, 24.0), _radio("na", 149, 80, 4, 8, 4.2)]),
        _ap(13, "Upstairs AP", "172.20.4.13", on=(1, 5), mbps=(2.4, 0.6), days=41, cpu=3.1,
            radios=[_radio("ng", 11, 20, 2, 19, 7.5), _radio("na", 100, 80, 4, 5, 3.0)]),
        _gone(14, "Patio AP", 1, 7),
    ],
    "market": [
        _switch(2, "Market Switch", "172.20.8.2", "172.20.8.1", "ether3",
                {2: (21, 9.1, 18.7, 2.9), 3: (22, 6.9, 1.9, 0.4), 6: 24}),
        _ap(21, "Hall AP", "172.20.8.11", on=(2, 2), mbps=(18.7, 2.9), days=17, cpu=6.6,
            radios=[_radio("ng", 6, 20, 6, 44, 12.8), _radio("na", 44, 80, 11, 17, 5.0)]),
        _ap(22, "Counter AP", "172.20.8.12", on=(2, 3), mbps=(1.9, 0.4), days=17, cpu=2.8,
            radios=[_radio("ng", 11, 20, 3, 23, 9.9), _radio("na", 157, 80, 2, 4, 2.2)]),
        _ap(23, "Loading Dock AP", "172.20.8.13", on=(21, None), mbps=(0.8, 0.2), days=6, cpu=2.5,
            radios=[_radio("ng", 1, 20, 3, 28, 16.3), _radio("na", 44, 80, 0, 17, 0.0)]),
        _gone(24, "Storage AP", 2, 6),
    ],
}  # fmt: skip
_KINDS = ("laptop", "phone", "tablet", "phone", "speaker", "phone", "laptop", "printer")


def _clients(site: str, now: int) -> list[dict[str, Any]]:
    subnet = "172.20.5" if site == "library" else "172.20.9"
    out: list[dict[str, Any]] = []
    for ap in DEVICES[site]:
        total = ap["num_sta"]
        uplink = ap.get("uplink") or {}  # none while offline
        rate = uplink.get("rx_bytes-r", 0), uplink.get("tx_bytes-r", 0)
        weights = [1 / (i + 1) for i in range(total)]
        i = 0
        for radio in ap.get("radio_table_stats", []):
            for _ in range(radio["num_sta"]):
                n, share = len(out) + 1, weights[i] / sum(weights)
                connected = 900 + 731 * n
                out.append({
                    "display_name": f"{_KINDS[n % 8]}-{n:02d}", "ip": f"{subnet}.{20 + n}",
                    "mac": _mac(4096 + n + (512 if site == "market" else 0)),
                    "last_uplink_name": ap["name"], "radio": radio["radio"],
                    "essid": "Example Guests" if n % 3 == 0 else "Example Valley",
                    "channel": radio["channel"], "signal": -48 - (n * 7) % 30,
                    "tx_rate": 72_000 if radio["radio"] == "ng" else 866_000,
                    "rx_rate": 58_000 if radio["radio"] == "ng" else 650_000,
                    "wifi_tx_retries_percentage": radio["tx_retries_pct"],
                    "wifi_experience_score": 99 - radio["cu_total"] // 6,
                    "tx_bytes-r": rate[0] * share, "rx_bytes-r": rate[1] * share,
                    "tx_bytes": rate[0] * share * connected / 2,
                    "rx_bytes": rate[1] * share * connected / 2,
                    "uptime": connected, "first_seen": now - 86400 * (n % 40 + 1), "last_seen": now,
                })  # fmt: skip
                i += 1
    return out


def _history(site: str) -> list[dict[str, Any]]:
    out = []
    for ap in DEVICES[site]:
        for name, radio in zip(("wifi0", "wifi1"), ap.get("radio_table_stats", []), strict=False):
            five = radio["radio"] == "na"
            out.append({
                "device_mac": ap["mac"], "radio_name": name,
                "bytes": ap["uplink"]["rx_bytes-r"] * 86400 * (0.31 if five else 0.09),
                "utilization_avg": radio["cu_total"] * 0.8,
                "interference_avg": radio["cu_total"] * (0.1 if five else 0.55),
                "tx_retries_percentage": radio["tx_retries_pct"] * 0.9,
                "client_signal_avg": -66 if five else -61,
            })  # fmt: skip
    return out


def _event(at: float, severity: str, text: str, **names: str) -> dict[str, Any]:
    return {"timestamp": int(at * 1000), "severity": severity, "message_raw": text,
            "parameters": {key: {"name": name} for key, name in names.items()}}  # fmt: skip


def _events(site: str, now: float) -> list[dict[str, Any]]:
    lost = "{DEVICE} lost contact with the controller."
    if site == "market":
        return [_event(now - 9 * 86400, "HIGH", lost, DEVICE="Storage AP")]
    roam = "{CLIENT} roamed from {FROM} to {DEVICE}."
    return [
        _event(now - 260, "LOW", roam, CLIENT="phone-09", FROM="Front Desk AP",
               DEVICE="Reading Nook AP"),
        _event(now - 1900, "LOW", "{CLIENT} connected on {DEVICE}.", CLIENT="laptop-08",
               DEVICE="Reading Nook AP"),
        _event(now - 11520, "HIGH", lost, DEVICE="Patio AP"),
        _event(now - 11580, "MEDIUM", "Port 7 on {DEVICE} went down.", DEVICE="Library Switch"),
    ]  # fmt: skip


def _problems(site: str, now: float) -> list[dict[str, Any]]:
    rows = {
        "library": [("tablet-31", "AUTHENTICATION", 11, 2400), ("tablet-31", "AUTHENTICATION", 11,
                    2460), ("tablet-31", "AUTHENTICATION", 12, 2580), ("laptop-44", "DHCP", 12,
                    19800)],
        "market": [("phone-52", "DNS", 21, 30600)],
    }[site]  # fmt: skip
    return [
        {"client": {"name": who, "mac": _mac(8192 + int(who[-2:]))}, "failure_stage": stage,
         "ap_macs": [_mac(ap)], "start_time": int((now - ago) * 1000)}
        for who, stage, ap, ago in rows
    ]  # fmt: skip


def controller(now: float) -> Get:
    """The invented controller, as of ``now``."""

    wlan = {"security": "wpapsk", "wpa_mode": "wpa2", "enabled": True, "wlan_bands": ["2g", "5g"]}
    networks = [
        {"_id": "staff", "name": "Staff", "purpose": "corporate", "vlan_enabled": True, "vlan": 20},
        {"_id": "guest", "name": "Guests", "purpose": "guest", "vlan_enabled": True, "vlan": 30},
    ]
    wlans = [
        {**wlan, "name": "Example Valley", "networkconf_id": "staff"},
        {**wlan, "name": "Example Guests", "networkconf_id": "guest", "is_guest": True,
         "l2_isolation": True},
    ]  # fmt: skip
    neighbours = [
        {"essid": name, "bssid": _mac(12288 + n), "radio": radio, "channel": channel, "bw": width,
         "signal": signal, "ap_mac": _mac(ap), "security": "WPA2", "last_seen": int(now) - 60 * n}
        for n, (name, radio, channel, width, signal, ap) in enumerate([
            ("Corner Cafe", "ng", 1, 20, -58, 12), ("", "ng", 6, 20, -66, 11),
            ("Bike Repair", "ng", 1, 20, -71, 11), ("Corner Cafe", "na", 149, 80, -74, 12)])
    ]  # fmt: skip

    def get(path: str, seconds: float, body: Any = None) -> Any:
        if path == "/api/self/sites":
            return {"data": [{"name": s, "desc": s.title()} for s in DEVICES]}
        parts = path.partition("?")[0].split("/")
        site, what = (parts[3], "/".join(parts[4:])) if parts[1] == "api" else (
            parts[4], "/".join(parts[5:]))  # fmt: skip
        answers: dict[str, Callable[[], Any]] = {
            "stat/device": lambda: DEVICES[site],
            "clients/active": lambda: _clients(site, int(now)),
            "clients/history": lambda: _clients(site, int(now)),
            "wifi-stats/radios": lambda: {"radio_details": _history(site)},
            "wifi-connectivity": lambda: {"event_groups": _problems(site, now)},
            "system-log/all": lambda: [
                e for e in _events(site, now)
                if body["timestampFrom"] <= e["timestamp"] <= body["timestampTo"]
            ],
            "rest/networkconf": lambda: networks,
            "rest/wlanconf": lambda: wlans,
            "stat/rogueap": lambda: neighbours if site == "library" else [],
        }  # fmt: skip
        answer = answers[what]()
        return answer if isinstance(answer, dict) else {"data": answer}

    return get


def snapshot(now: datetime) -> dict[str, Any]:
    """``unifi.json`` for the UNIFI board."""

    report = UnifiDetailReader(SETTINGS, get=controller(now.timestamp())).read()
    online = sum(d.online for d in report.devices)
    return {
        "tool": "unifi",
        "generated_at": now.isoformat(),
        "data": {
            "console": SETTINGS.base_url,
            "counts": {"total": len(report.devices), "reachable": online},
            "devices": [],
            "wifi": report.to_dicts(),
        },
    }


# --- the example chats ---------------------------------------------------------------------------


def _step(now: datetime, tool: str, **arguments: Any) -> dict[str, Any]:
    get = controller(now.timestamp())
    if tool == "unifi_detail":
        name = arguments.get("name_contains")
        text = render_detail(UnifiDetailReader(SETTINGS, get=get).read(name_filter=name))
    else:
        assert now.tzinfo is not None
        report = query(SETTINGS, **arguments, tz=now.tzinfo, get=get, now=now.timestamp())
        text = "\n".join(report.lines)
    long = len(text) > _CLIP
    return {"name": tool, "arguments": arguments, "error": False, "truncated": long,
            "result": text[:_CLIP] + " …[trimmed]" if long else text}  # fmt: skip


def _turn(question: str, answer: str, *tools: dict[str, Any]) -> dict[str, Any]:
    steps = [{"tool": t["name"], "arguments": t["arguments"], "result": t["result"],
              "error": False, "after_ms": 900} for t in tools]  # fmt: skip
    usage = {"input_tokens": 0, "output_tokens": 0, "model_calls": 0}
    return {"question": question, "steps": steps, "answer": answer,
            "report": {"model": "", "tools": list(tools), "usage": usage, "cost_usd": None,
                       "note": NOTE}}  # fmt: skip


def recordings(now: datetime) -> list[dict[str, Any]]:
    """Two short conversations, in the chat preview's recording format."""

    dropped = datetime.fromtimestamp(now.timestamp() - 11520, now.tzinfo)
    busiest = _turn(
        "Which access point is busiest, and which switch port is it on?",
        "**Reading Nook AP** in Library is the busiest: **24 wifi clients** and about **41 Mbps** "
        "down right now. The next one, Hall AP in Market, has 17 clients and 19 Mbps.\n\n"
        "It is plugged into **Library Switch, port 3**, at 1 Gbps and drawing 9.8 W.",
        _step(now, "unifi_detail"),
    )
    patio = _turn(
        "The patio access point is offline. Where is it plugged in, and when did it drop?",
        f"Patio AP was last on **Library Switch, port 7**. The controller lost it at "
        f"**{dropped:%H:%M}** today, about 3 hours ago.\n\nPort 7 itself went down a minute "
        "earlier, so start with the cable or the power at that port, not the wifi settings.",
        _step(now, "unifi_detail", name_contains="patio"),
        _step(now, "unifi_query", kind="events", contains="patio"),
        _step(now, "unifi_query", kind="events", contains="port 7"),
    )
    slow = _turn(
        "Why is wifi slow in the reading nook?",
        "The 2.4 GHz channel there is full. **Reading Nook AP** and **Front Desk AP** both use "
        "**channel 1**, so they share the same airtime, and two neighbours' networks are on it "
        "too:\n\n"
        "- Reading Nook AP: 78% busy, 31% of packets sent again, 15 clients\n"
        "- Front Desk AP: 71% busy, 24% sent again, 7 clients\n\n"
        "It has been like this all day: 62% busy on average. Moving Front Desk AP to "
        "**channel 6**, which no other access point in Library uses, should help both. "
        "The 5 GHz side is fine (22% busy), so devices that can use it are better off there. "
        "obi only reads: you make the change in UniFi.",
        _step(now, "unifi_detail", name_contains="reading"),
        _step(now, "unifi_detail", name_contains="front desk"),
        _step(now, "unifi_query", kind="radio_history", contains="reading"),
        _step(now, "unifi_query", kind="neighbours", contains="channel 1 ("),
    )
    trouble = _turn(
        "Who had trouble connecting today?",
        "Three devices:\n\n"
        "- **tablet-31** failed three times at the password step, on Reading Nook AP and Front "
        "Desk AP. It most likely has the wrong password saved.\n"
        "- **laptop-44** did not get an address (DHCP) on Front Desk AP, once.\n"
        "- **phone-52** joined Hall AP but could not look up names (DNS), once.\n\n"
        "Only the tablet looks like a lasting problem.",
        _step(now, "unifi_query", kind="connection_problems"),
    )
    return [
        {
            "format_version": 1, "id": f"rec-wifi-{n}", "title": turns[0]["question"],
            "surface": "chat", "invented": True, "turns": turns, "entities": [],
        }
        for n, turns in enumerate(([busiest, patio], [slow, trouble]), start=1)
    ]  # fmt: skip
