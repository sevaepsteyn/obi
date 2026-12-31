"""Feature 167: traffic, client counts and ports from the UniFi controller's own API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core.audit import AuditTrail
from obi.core.config import Secret, UnifiNetworkSettings
from obi.core.drivers import unifi_detail as ud
from obi.core.drivers.unifi_common import UnifiError
from obi.core.models import SourceOutcome
from obi.core.snapshot import build_unifi
from obi.core.toolset import ToolContext, _unifi_detail, build_chat_tools
from tests.fakes import chat_config

SW, AP, OLD, ROUTER = (f"02:00:00:00:00:0{n}" for n in (1, 2, 3, 9))


def _switch(**over: Any) -> dict[str, Any]:
    port = {"up": True, "speed": 1000, "tx_bytes-r": 0.0, "rx_bytes-r": 0.0}
    return {
        "name": "Shed switch", "type": "usw", "state": 1, "mac": SW, "ip": "192.0.2.2",
        "uplink": {"type": "wire", "port_idx": 1, "uplink_mac": ROUTER, "speed": 1000,
                   "rx_bytes-r": 0.0, "tx_bytes-r": 0.0, "rx_bytes": 5e9, "tx_bytes": 1e9},
        "lldp_table": [
            {"local_port_idx": 1, "port_id": "ether5", "mgmt_ips": ["fe80::1", "192.0.2.1"]},
        ],
        "port_table": [
            {**port, "port_idx": 1, "name": "Port 1", "is_uplink": True},
            {**port, "port_idx": 5, "name": "Port 5", "poe_enable": True, "poe_power": "8.51",
             "last_connection": {"mac": AP}},
            {**port, "port_idx": 7, "name": "Port 7", "up": False, "speed": 0,
             "last_connection": {"mac": OLD}},
        ],
        **over,
    }  # fmt: skip


def _ap(**over: Any) -> dict[str, Any]:
    return {
        "name": "Barn AP", "type": "uap", "state": 1, "mac": AP, "ip": "192.0.2.3", "num_sta": 12,
        "uptime": 60, "version": "8.1", "x_authkey": "SECRET-KEY",
        "model": "U7", "satisfaction": 98, "system-stats": {"cpu": "2.5", "mem": "58.3"},
        "uplink": {"type": "wire", "port_idx": 1, "uplink_mac": SW, "uplink_remote_port": 5,
                   "speed": 1000, "rx_bytes-r": 250_000.0, "tx_bytes-r": 125.0,
                   "rx_bytes": 2e9, "tx_bytes": 1e9},
        "radio_table_stats": [
            {"radio": "ng", "channel": 1, "bw": 20, "num_sta": 9, "cu_total": 70,
             "tx_retries_pct": 21.7},
            {"radio": "na", "channel": 36, "bw": 80, "num_sta": 3, "cu_total": 4,
             "tx_retries_pct": 0.0},
        ],
        "vap_table": [
            {"essid": "Guests", "num_sta": 9, "x_passphrase": "SECRET-WIFI"},
            {"essid": "Guests", "num_sta": 2}, {"essid": "Crew", "num_sta": 1},
        ],
        **over,
    }  # fmt: skip


def _offline(**over: Any) -> dict[str, Any]:
    last = {"type": "wire", "port_idx": 1, "uplink_mac": SW, "uplink_remote_port": 7}
    return {"name": "Old AP", "type": "uap", "state": 0, "mac": OLD, "num_sta": 0,
            "last_uplink": last, **over}  # fmt: skip


SITES = {"data": [{"name": "a1", "desc": "Farm"}, {"name": "b2", "desc": "Annex"}]}


def _get(devices: list[dict[str, Any]], *, annex: Any = None) -> ud.Get:
    def get(path: str, seconds: float, body: Any = None) -> Any:
        assert seconds > 0
        farm = {"/api/self/sites": SITES, "/api/s/a1/stat/device": {"data": devices}}
        answer = farm.get(path, annex)
        if isinstance(answer, Exception):
            raise answer
        return answer or {"data": []}

    return get


def _settings(**over: Any) -> UnifiNetworkSettings:
    return UnifiNetworkSettings(
        base_url="https://unifi.example", api_key=Secret("k"), questions=True, **over
    )


def _read(devices: list[dict[str, Any]], annex: Any = None, **over: Any) -> ud.DetailReport:
    return ud.UnifiDetailReader(_settings(**over), get=_get(devices, annex=annex)).read()


def test_an_access_point_with_its_port_traffic_and_clients() -> None:
    ap = next(d for d in _read([_switch(), _ap()]).devices if d.kind == "ap")
    assert (ap.site, ap.clients, ap.down_bps, ap.up_bps) == ("Farm", 12, 2_000_000, 1000)
    assert ap.uplink == ud.Uplink(True, "Shed switch", "5", 1000)
    assert [(r.band, r.clients, r.busy_pct) for r in ap.radios] == [("2.4", 9, 70), ("5", 3, 4)]
    assert ap.networks == {"Guests": 11, "Crew": 1}
    assert (ap.cpu_pct, ap.memory_pct, ap.experience_pct) == (2.5, 58.3, 98)


def test_a_switch_names_what_is_on_each_port() -> None:
    switch = _read([_switch(), _ap(), _offline()]).devices[0]
    assert switch.uplink == ud.Uplink(True, "192.0.2.1", "ether5", 1000)
    assert [(p.number, p.up, p.device, p.poe_watts) for p in switch.ports] == [
        (1, True, "192.0.2.1", None), (5, True, "Barn AP", 8.51), (7, False, "Old AP", None),
    ]  # fmt: skip


def test_a_switch_that_reported_no_traffic_is_not_idle() -> None:
    raw = _switch()
    switch = _read([raw]).devices[0]
    assert switch.down_bps is None and {p.to_device_bps for p in switch.ports} == {None}
    raw["port_table"][1]["tx_bytes-r"] = 1000.0
    ports = _read([raw]).devices[0].ports
    assert [p.to_device_bps for p in ports] == [0, 8000, None]  # a port that is down has no rate


def test_an_offline_device_says_where_it_was() -> None:
    report = _read([_switch(), _offline()])
    old = report.devices[-1]
    assert not old.online and old.clients is None and old.down_bps is None
    assert "OFFLINE Old AP; last seen on: Shed switch port 7" in ud.render_detail(report)


@pytest.mark.parametrize(
    ("link", "words"),
    [
        ({"type": "wireless", "uplink_mac": AP}, "over wifi (mesh) to Barn AP"),
        ({"type": "wire", "uplink_mac": ROUTER}, f"does not list ({ROUTER}) (port not reported)"),
        (None, "uplink unknown"),
    ],
)
def test_other_uplinks(link: dict[str, Any] | None, words: str) -> None:
    report = _read([_ap(), _offline(last_uplink=link)])
    assert words in ud.render_detail(report)


def test_no_credential_is_taken_from_the_answer() -> None:
    report = _read([_switch(), _ap()])
    assert "SECRET" not in ud.render_detail(report) + json.dumps(report.to_dicts())


def test_sites_and_names_are_filtered() -> None:
    assert _read([_ap()], sites=["annex"]).devices == []
    reader = ud.UnifiDetailReader(_settings(), get=_get([_switch(), _ap()]))
    (ap,) = reader.read(name_filter="barn").devices
    assert ap.uplink is not None and ap.uplink.to == "Shed switch"  # named although filtered out


def test_failures_are_outcomes() -> None:
    timeout = UnifiError(SourceOutcome.TIMED_OUT, "too slow")
    partial = _read([_ap()], annex=timeout)
    assert partial.outcome is SourceOutcome.REACHABLE and len(partial.devices) == 1
    assert "PARTIAL: not read: Annex (too slow)" in ud.render_detail(partial)
    assert _read([], annex=timeout, sites=["Annex"]).outcome is SourceOutcome.TIMED_OUT
    strange = ud.UnifiDetailReader(_settings(), get=lambda *_: {"data": "?"}).read()
    assert strange.devices == []
    odd = [{"type": "uap", "state": 1, "uplink": "?", "vap_table": 3, "radio_table_stats": [{}]}]
    assert "unnamed" in ud.render_detail(_read(odd))


def test_the_key_goes_in_the_header_only(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401 if len(seen) == 1 else 200, text="<html>")

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **_: client(transport=httpx.MockTransport(answer))
    )
    reader = ud.UnifiDetailReader(_settings())
    assert reader.read().outcome is SourceOutcome.AUTH_FAILED
    assert "no JSON" in str(reader.read().detail)
    assert seen[0].method == "GET" and seen[0].headers["X-API-KEY"] == "k"
    assert str(seen[0].url) == "https://unifi.example/proxy/network/api/self/sites"


# --- the tool, the command and the snapshot --------------------------------------------------


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch) -> None:
    get = _get([_switch(), _ap(), _offline()])
    monkeypatch.setattr(ud.UnifiApi, "_http", lambda _self, p, s, b=None: get(p, s, b))


def test_the_tool_answers_and_is_audited_once(tmp_path: Path, controller: None) -> None:
    config = chat_config(tmp_path, routeros=True)
    ctx = ToolContext(config=config, driver=None, audit=AuditTrail(config.audit_path))
    assert "No UniFi Network console" in _unifi_detail(ctx, {})
    config.unifi_network = _settings()
    (tool,) = [t for t in build_chat_tools(config) if t.name == "unifi_detail"]
    assert not tool.mutating
    out = tool.handler(ctx, {"name_contains": "barn"})
    assert "SITE Farm: 12 wifi clients; 1 online, 0 offline" in out
    assert "uplink: Shed switch port 5 at 1000 Mbps" in out
    assert "No UniFi devices matching 'zzz'" in tool.handler(ctx, {"name_contains": "zzz"})
    assert config.audit_path.read_text().count('"unifi_detail"') == 2


def test_the_command(tmp_path: Path, controller: None) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        f'audit_path = "{tmp_path}/audit.log"\n'
        '[unifi-network]\nbase_url = "https://unifi.example"\napi_key = "k"\n'
    )
    run = CliRunner().invoke(app, ["unifi", "detail", "--scope", str(path)])
    assert run.exit_code == 0 and "OFFLINE Old AP" in run.output
    run = CliRunner().invoke(app, ["unifi", "detail", "old", "--json", "--scope", str(path)])
    assert json.loads(run.output)["devices"][0]["uplink"]["port"] == "7"


@pytest.mark.parametrize("wifi", [True, False])
def test_the_snapshot_has_the_detail_only_when_asked(
    tmp_path: Path, controller: None, wifi: bool
) -> None:
    from obi.core.drivers.unifi_network import UnifiNetworkController

    data = build_unifi(
        UnifiNetworkController(_settings(), official=lambda _t: []),
        audit=AuditTrail(tmp_path / "audit.log"), console="c", name_filter=None, timeout=5.0,
        reason="test", wifi=ud.UnifiDetailReader(_settings()) if wifi else None,
    )["data"]  # fmt: skip
    assert ("wifi" in data) is wifi
    assert not wifi or data["wifi"][1]["uplink"]["port"] == "5"
