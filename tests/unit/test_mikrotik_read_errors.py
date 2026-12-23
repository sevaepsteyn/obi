"""Feature 142 (US1): a router that dies mid-read yields an error result, never an exception."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from obi.core.config import RouterosSettings, Secret
from obi.core.drivers.mikrotik import MikrotikDriver

FAULTS = [TimeoutError("timed out"), ConnectionResetError(54, "reset"), OSError(65, "no route")]


class _DyingApi:
    """Connects fine; every read delivers one row, then the socket fails."""

    def __init__(self, fault: Exception) -> None:
        self.fault = fault
        self.closed = False

    def _rows(self) -> Iterator[dict[str, Any]]:
        yield {"seq": 0, "host": "192.0.2.9", "time": "1ms"}
        raise self.fault

    def __call__(self, cmd: str, /, **kwargs: Any) -> Iterator[dict[str, Any]]:
        return self._rows()

    def path(self, *segments: str) -> _DyingApi:
        return self

    def select(self, *keys: Any) -> _DyingApi:
        return self

    def where(self, *conditions: Any) -> _DyingApi:
        return self

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return self._rows()

    def close(self) -> None:
        self.closed = True


def _driver(fault: Exception, opened: list[_DyingApi] | None = None) -> MikrotikDriver:
    def connect(address: str, timeout: float) -> Any:
        api = _DyingApi(fault)
        if opened is not None:
            opened.append(api)
        return api

    return MikrotikDriver(
        RouterosSettings(username="u", password=Secret("p")), connect=connect
    )


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: type(f).__name__)
def test_ping_and_read_path_report_the_fault(fault: Exception) -> None:
    driver = _driver(fault)
    ping = driver.ping("192.0.2.1", "192.0.2.2", count=2, timeout=1)
    assert ping.error and ping.sent == 0  # a failure, not a short success
    read = driver.read_path("192.0.2.1", ("tool", "netwatch"), timeout=1, max_records=5)
    assert read.error and read.records == []


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: type(f).__name__)
def test_every_mapped_read_is_total(fault: Exception) -> None:
    driver = _driver(fault)
    for name in (
        "fetch_ospf_lsa", "fetch_ospf_instances", "fetch_ospf_areas",
        "fetch_ospf_interface_templates", "fetch_ospf_interfaces", "fetch_ospf_neighbors_full",
        "fetch_vlan_parents", "fetch_router_addresses",
    ):  # fmt: skip
        assert getattr(driver, name)("192.0.2.1", timeout=1) == [], name


def test_session_replaces_a_dead_connection_once() -> None:
    opened: list[_DyingApi] = []
    driver = _driver(TimeoutError("timed out"), opened)
    with driver.session("192.0.2.1", timeout=1) as session:
        for _ in range(4):
            assert session.fetch_vlan_parents() == []
    assert len(opened) == 2 and all(api.closed for api in opened)
