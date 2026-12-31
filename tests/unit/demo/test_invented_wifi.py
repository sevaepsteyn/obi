"""Feature 169: the demo's wifi is made up, consistent, and marked as such."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

from obi.core.demo import invented_wifi
from obi.core.demo.export import DatasetView, add_invented_wifi
from obi.core.drivers.unifi_query import KINDS, query

NOW = datetime(2025, 6, 5, 15, 59, 59, tzinfo=ZoneInfo("America/Los_Angeles"))


def test_the_board_has_every_column_filled() -> None:
    data = invented_wifi.snapshot(NOW)["data"]
    assert data["counts"] == {"total": 10, "reachable": 8}
    aps = [d for d in data["wifi"] if d["kind"] == "ap" and d["online"]]
    assert all(d["clients"] and d["down_bps"] and d["uplink"]["to"] for d in aps)
    gone = {d["name"]: (d["uplink"]["to"], d["uplink"]["port"])
            for d in data["wifi"] if not d["online"]}  # fmt: skip
    assert gone == {"Patio AP": ("Library Switch", "7"), "Storage AP": ("Market Switch", "6")}


def test_the_clients_add_up() -> None:
    get = invented_wifi.controller(NOW.timestamp())
    for site, devices in invented_wifi.DEVICES.items():
        clients = get(f"/v2/api/site/{site}/clients/active", 1.0, None)["data"]
        assert len(clients) == sum(d["num_sta"] for d in devices)
        assert len({c["mac"] for c in clients}) == len(clients)
        for ap in devices:
            down = sum(c["tx_bytes-r"] for c in clients if c["last_uplink_name"] == ap["name"])
            if ap["type"] == "uap" and ap["num_sta"]:
                assert abs(down - ap["uplink"]["rx_bytes-r"]) < 1


def test_every_question_has_an_answer() -> None:
    get = invented_wifi.controller(NOW.timestamp())
    for kind in KINDS:
        report = query(
            invented_wifi.SETTINGS, kind, tz=ZoneInfo("UTC"), get=get, now=NOW.timestamp()
        )
        assert report.matched, kind


def test_the_answers_say_what_the_tools_said() -> None:
    known = {d["name"] for devices in invented_wifi.DEVICES.values() for d in devices}
    slow = invented_wifi.recordings(NOW)[1]["turns"][0]
    seen = "\n".join(step["result"] for step in slow["steps"])
    for number in re.findall(r"(\d+)% (?:busy|of packets|sent)", slow["answer"]):
        assert re.search(rf"\b{number}(\.\d)?%", seen), number
    for recording in invented_wifi.recordings(NOW):
        assert recording["invented"]
        for turn in recording["turns"]:
            named = re.findall(r"(?:[A-Z][a-z]+ )+(?:AP|Switch)\b", turn["answer"])
            assert {name.removeprefix("Moving ") for name in named} <= known
            assert turn["report"]["note"] == "invented example"  # no made-up tokens or cost
            assert turn["report"]["cost_usd"] is None


def test_the_examples_follow_the_operators_recordings(tmp_path: Path) -> None:
    chat = tmp_path / "data" / "chat"
    chat.mkdir(parents=True)
    (chat / "index.json").write_text(json.dumps({"recordings": [{"id": "rec-own"}]}))
    view: Any = SimpleNamespace(now=NOW)
    assert add_invented_wifi(cast(DatasetView, view), tmp_path) == 2
    listed = [r["id"] for r in json.loads((chat / "index.json").read_text())["recordings"]]
    assert listed == ["rec-own", "rec-wifi-1", "rec-wifi-2"]
    assert all((chat / f"{name}.json").exists() for name in listed[1:])
