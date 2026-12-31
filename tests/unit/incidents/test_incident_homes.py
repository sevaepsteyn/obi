"""Feature 165: a home router is a place of its own, and follows the site it hangs off."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path
from typing import Any

import pytest

from obi.core.config import ConfigError, load_config
from obi.core.incidents.engine import MINUTE
from obi.core.incidents.inbox import Desk, Entry
from obi.core.incidents.map import Place, SiteMap
from tests.unit.incidents import test_incident_service as service
from tests.unit.incidents.test_incident_rules import NAMES
from tests.unit.incidents.test_incident_service import World, _config

HOMES = [f"home-gw-{n:02d}" for n in range(12)]
RULE = (("home-gw-*", "cedar"),)
CEDAR = ["cedar-gw", "hub-ptp-cedar-60", "hub-ptp-cedar-05"]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(service, "NAMES", [*NAMES, *HOMES])
    world = World(tmp_path, homes=RULE)
    world.run(120)
    return world


def _fail(world: World, *names: str) -> None:
    world.down.update({n: world.now for n in names})


def _entries(world: World) -> list[Entry]:
    inbox = Desk(world.path, UTC).read(world.now)
    assert inbox is not None
    return list(inbox.entries)


def test_the_map_places_homes_apart_from_sites() -> None:
    sites = SiteMap.build([*NAMES, *HOMES], home="hub", homes=RULE)
    assert "home" not in sites.sites
    assert sites.locate("HOME-gw-03") == Place("home-gw-03", "device", ("home-gw-03",))
    assert sites.cut_off({"cedar-gw"}) == {"cedar", *HOMES}
    first = SiteMap.build([*NAMES, *HOMES], home="hub", homes=[("home-gw-0*", "relay"), *RULE])
    assert (first.homes["home-gw-03"], first.homes["home-gw-11"]) == ("relay", "cedar")


def test_one_home_is_one_small_incident(world: World) -> None:
    _fail(world, HOMES[0])
    world.run(4 * 60)
    assert _entries(world) == []  # someone may just have restarted it
    _fail(world, HOMES[1])
    world.run(10 * 60)
    assert {(e.headline.split(" since")[0], e.severity) for e in _entries(world)} == {
        ("home-gw-00 is unreachable", "degraded"),
        ("home-gw-01 is unreachable", "degraded"),
    }


def test_homes_that_fail_together_are_one_incident_named_for_what_they_share(world: World) -> None:
    _fail(world, *HOMES[:5])
    world.run(10 * 60)
    (entry,) = _entries(world)
    assert entry.headline.startswith("5 home routers behind cedar are down")
    assert "home-gw-04" in entry.details[0]


def test_a_site_takes_its_homes_with_it_and_does_not_wait_for_the_last(world: World) -> None:
    _fail(world, *CEDAR, *HOMES)
    world.run(5 * 60)
    (entry,) = _entries(world)
    assert (entry.headline.split(" since")[0], entry.severity) == ("cedar is down", "outage")
    assert "Cut off behind it: 12 home routers" in entry.details
    assert not any("home-gw-" in n.text for n in entry.news)

    world.down = {HOMES[7]: world.now - 5 * MINUTE}
    world.run(40 * 60)
    down, over = _entries(world)
    assert over.headline.startswith("cedar was down") and not over.down
    assert down.headline.startswith("home-gw-07 is unreachable")


def test_another_site_failing_with_it_stays_apart(world: World) -> None:
    _fail(world, *CEDAR, *HOMES, "delta-gw", "hub-ptp-delta-60")
    world.run(5 * 60)
    assert {e.headline.split(" since")[0] for e in _entries(world)} == {
        "cedar is down", "delta is down"
    }  # fmt: skip


@pytest.mark.parametrize("entry", ['match = "x-*"', 'match = "x-*"\nbehind = 3', 'behind = "x"'])
def test_a_rule_needs_both_halves(tmp_path: Path, entry: str) -> None:
    head = '[incidents]\nhome_site = "hub"\n[[incidents.homes]]\n'
    with pytest.raises(ConfigError, match="incidents.homes"):
        load_config(_config(tmp_path, head + entry + "\n"))
    good: Any = load_config(_config(tmp_path, head + 'match = "Home-GW-*"\nbehind = "Cedar"\n'))
    assert good.incidents.homes == RULE
