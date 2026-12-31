"""Feature 167: clients, history, events and the air, asked of the UniFi controller."""

from __future__ import annotations

import time
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core.audit import AuditTrail
from obi.core.config import Secret, UnifiNetworkSettings
from obi.core.drivers import unifi_detail
from obi.core.drivers.unifi_common import UnifiError
from obi.core.drivers.unifi_query import KINDS, QueryReport, query
from obi.core.models import SourceOutcome
from obi.core.toolset import ToolContext, _unifi_query, build_chat_tools, build_watch_tools
from tests.fakes import chat_config

NOW = int(time.time())
AP = "02:00:00:00:00:02"


def _client(n: int, **over: Any) -> dict[str, Any]:
    return {
        "display_name": f"Phone {n}", "ip": f"192.0.2.{n}", "mac": f"02:00:00:00:01:{n:02d}",
        "last_uplink_name": "Barn AP", "essid": "Crew", "radio": "na", "channel": 36,
        "signal": -60, "tx_rate": 866000, "rx_rate": 650000, "tx_bytes-r": 1000.0 * n,
        "rx_bytes-r": 0, "tx_bytes": 2e9, "rx_bytes": 5e6, "uptime": 3700,
        "wifi_tx_retries_percentage": 3.2, "wifi_experience_score": 97, "x_psk": "SECRET", **over,
    }  # fmt: skip


def _event(n: int) -> dict[str, Any]:
    return {"timestamp": (NOW - n) * 1000, "severity": "LOW",
            "message_raw": "{CLIENT} joined",
            "parameters": {"CLIENT": {"name": f"Phone {n}"}}}  # fmt: skip


ANSWERS: dict[str, Any] = {
    "/api/self/sites": [{"name": "a1", "desc": "Farm"}],
    "/api/s/a1/stat/device": [
        {"mac": AP, "name": "Barn AP", "radio_table": [{"name": "wifi0", "radio": "ng"}]}
    ],
    "/v2/api/site/a1/clients/active": [
        _client(1), _client(2, is_guest=True, blocked=True), _client(3, is_wired=True)
    ],
    "/v2/api/site/a1/clients/history": [
        {"hostname": "Old", "last_seen": NOW - 7200, "first_seen": NOW - 90000},
        {"hostname": "New", "last_seen": NOW - 60, "first_seen": NOW - 90000},
    ],
    "/v2/api/site/a1/wifi-stats/radios": {"radio_details": [
        {"device_mac": AP, "radio_name": "wifi0", "bytes": 3e9, "utilization_avg": 55.0,
         "interference_avg": 34.5, "tx_retries_percentage": 20.0, "client_signal_avg": -63.4},
    ]},
    "/v2/api/site/a1/wifi-connectivity": {"event_groups": [
        {"client": {"name": "Tablet"}, "failure_stage": "DNS", "start_time": NOW * 1000,
         "ap_macs": [AP]},
        {"client": {"name": "Fine"}, "failure_stage": None, "start_time": NOW * 1000},
    ]},
    "/v2/api/site/a1/system-log/all": [_event(n) for n in range(3)],
    "/api/s/a1/rest/networkconf": [
        {"_id": "n", "name": "Lan", "purpose": "corporate", "vlan_enabled": True, "vlan": 40}
    ],
    "/api/s/a1/rest/wlanconf": [
        {"name": "Crew", "enabled": True, "security": "wpapsk", "wpa_mode": "wpa2",
         "networkconf_id": "n", "wlan_bands": ["2g", "5g"], "x_passphrase": "SECRET"},
        {"name": "Hall", "enabled": False, "security": "open", "wpa_mode": "wpa2"},
    ],
    "/api/s/a1/stat/rogueap": [
        {"essid": "Far", "signal": -80, "radio": "ng", "ap_mac": AP},
        {"essid": "", "signal": -40, "radio": "ng", "ap_mac": AP},
    ],
}  # fmt: skip


class Controller:
    def __init__(self) -> None:
        self.answers = dict(ANSWERS)
        self.calls: list[tuple[str, Any]] = []

    def __call__(self, path: str, seconds: float, body: Any = None) -> Any:
        self.calls.append((path, body))
        answer = self.answers[path.partition("?")[0]]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, dict) else {"data": answer}

    def ask(self, kind: str, **over: Any) -> QueryReport:
        return query(_settings(), kind, tz=UTC, get=self, **over)


def _settings() -> UnifiNetworkSettings:
    return UnifiNetworkSettings(
        base_url="https://unifi.example", api_key=Secret("k"), questions=True
    )


@pytest.mark.parametrize(
    ("kind", "words"),
    [
        ("clients", "Phone 1 (192.0.2.1, 02:00:00:00:01:01): on Barn AP, wifi 'Crew', 5 GHz "
                    "channel 36, signal -60 dBm, retries 3%, link rate 866/650 Mbps, "
                    "experience 97%; now "
                    "down 8 kbps, up 0 kbps; this session down 2.0 GB, up 5.0 MB; connected 1h1m"),
        ("past_clients", "Old: last seen "),
        ("radio_history", "Barn AP, 2.4 GHz: 3.0 GB both ways, channel 55% busy on average"),
        ("connection_problems", "Tablet: failed at dns on Barn AP"),
        ("events", "[low] Phone 0 joined"),
        ("networks", "wifi 'Crew': on, security wpapsk wpa2, bands 2g, 5g, network 'Lan'"),
        ("neighbours", "'Far' None (unknown maker): 2.4 GHz channel None"),
    ],
)  # fmt: skip
def test_each_kind(kind: str, words: str) -> None:
    text = "\n".join(Controller().ask(kind).lines).replace("Old ()", "Old").replace("t ()", "t")
    assert words in text and "SITE Farm" in text and "SECRET" not in text


def test_every_kind_is_covered() -> None:
    controller = Controller()
    for kind in KINDS:
        assert controller.ask(kind).lines, kind
    assert "ask for one of" in str(controller.ask("passwords").detail)
    posts = {path for path, body in controller.calls if body is not None}
    assert posts == {"/v2/api/site/a1/system-log/all"}  # a filter; everything else is a GET


def test_order_marks_and_text() -> None:
    lines = Controller().ask("clients").lines
    assert [line[2:9] for line in lines[1:]] == ["Phone 3", "Phone 2", "Phone 1"]
    assert "wired to Barn AP" in lines[1] and "[guest] [blocked]" in lines[2]
    assert Controller().ask("clients", contains="192.0.2.2").matched == 1
    assert "open, no password" in Controller().ask("networks", contains="hall").lines[1]
    assert Controller().ask("neighbours").lines[1].startswith("- '(hidden)'")
    assert Controller().ask("connection_problems").matched == 1


def test_the_window() -> None:
    controller = Controller()
    controller.ask("radio_history", hours=9999, hours_ago=2)
    query_text = controller.calls[-1][0].partition("?")[2]
    start, end = (int(part.partition("=")[2]) for part in query_text.split("&"))
    assert end - start == 168 * 3_600_000 and abs(end / 1000 - (time.time() - 7200)) < 60
    assert controller.ask("past_clients", hours_ago=1).matched == 1  # "New" came later


def test_limits_are_per_site_and_said() -> None:
    controller = Controller()
    controller.answers["/api/self/sites"] = [{"name": "a1", "desc": s} for s in ("Farm", "Annex")]
    lines = controller.ask("clients", limit=2).lines
    assert lines[0] == "SITE Farm: 2 shown of 3" and lines[3] == "SITE Annex: 2 shown of 3"
    controller.answers["/v2/api/site/a1/system-log/all"] = [_event(n) for n in range(100)]
    assert "at least" in controller.ask("events", limit=5).lines[0]
    assert controller.ask("events", contains="nobody").lines == []
    assert sum(body is not None for _, body in controller.calls) < 25  # bounded


def test_failures_are_outcomes() -> None:
    controller = Controller()
    controller.answers["/v2/api/site/a1/clients/active"] = UnifiError(
        SourceOutcome.UNREACHABLE, "HTTP 404"
    )
    assert controller.ask("clients").outcome is SourceOutcome.UNREACHABLE


def test_the_tool_and_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    controller = Controller()
    monkeypatch.setattr(
        unifi_detail.UnifiApi, "_http", lambda _self, p, s, b=None: controller(p, s, b)
    )
    config = chat_config(tmp_path, routeros=True)
    ctx = ToolContext(config=config, driver=None, audit=AuditTrail(config.audit_path))
    assert "No UniFi Network console" in _unifi_query(ctx, {"kind": "clients"})
    config.unifi_network = _settings()
    (tool,) = [t for t in build_chat_tools(config) if t.name == "unifi_query"]
    assert not tool.mutating
    assert "unifi_query" not in {t.name for t in build_watch_tools(config)}
    assert "Phone 2" in tool.handler(ctx, {"kind": "clients", "contains": "phone 2", "limit": "x"})
    assert "ask for one of" in tool.handler(ctx, {"kind": "nonsense"})
    assert "Nothing matched" in tool.handler(ctx, {"kind": "clients", "contains": "zzz"})
    assert config.audit_path.read_text().count('"unifi_query"') == 3

    path = tmp_path / "config.toml"
    path.write_text(
        f'audit_path = "{tmp_path}/audit.log"\n'
        '[unifi-network]\nbase_url = "https://unifi.example"\napi_key = "k"\n'
    )
    run = CliRunner().invoke(app, ["unifi", "query", "clients", "phone 1", "--scope", str(path)])
    assert run.exit_code == 0 and "Phone 1" in run.output and "Phone 2" not in run.output
