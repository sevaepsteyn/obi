"""Feature 156: what an incident told is not told again, and nothing else is ever withheld."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from obi.core import dash, service, watch
from obi.core.config import Config, DashPagerSettings, DashSettings, load_config
from obi.core.dash import Board, Item, PagerEvent, PagerMember, Tile
from obi.core.incidents import cover as cov
from obi.core.incidents.cover import HOLD, SEND, WITHHOLD, Cover, Fold, Verdict
from obi.core.incidents.engine import HOUR, MINUTE, SECOND
from obi.core.incidents.service import BLIND
from obi.core.watch import WatchFinding
from tests.unit.incidents.test_incident_messages import Told
from tests.unit.incidents.test_incident_rules import NAMES

RELAY = [n for n in NAMES if n.split("-")[0] in ("relay", "alpha", "bravo") or "-relay-" in n]


class Both(Told):
    """The incident service and the dashboard's pager over one network, one Slack each."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path)
        path = tmp_path / "config.toml"
        path.write_text(
            f'[logs]\ndb_path = "{self.logs_path}"\n'
            f'[[logs.collectors]]\nname = "c"\naddress = "c1"\n'
            f'[dash]\nping_router = "hub-gw"\nstate_dir = "{tmp_path}"\n'
            f'[slack]\nbot_token = "xoxb-1"\napp_token = "xapp-1"\nallowlist = ["U1"]\n'
            f'[incidents]\nstage = "fold"\ndb_path = "{self.path}"\n'
        )
        path.chmod(0o600)
        self.config: Config = load_config(path)
        self.beat = tmp_path / "beat.json"
        spec = service.incidents_spec()
        monkeypatch.setattr(service, "incidents_spec", lambda: _Spec(spec, self.beat))
        self.dash = DashSettings(state_dir=tmp_path, pager=DashPagerSettings(enabled=True))
        self.pages: list[str] = []
        self.folding = True
        self.alive = True
        self.slack_ok = True
        self.outcomes: list[Any] = []

    def slack(self, event: PagerEvent) -> tuple[bool, str | None]:
        if not self.slack_ok:
            return False, "down"
        self.pages.append(dash.format_slack_page(event))
        return True, None

    def cover(self) -> Cover:
        return Cover.load(self.config, self.now)

    def minute(self) -> None:
        """A minute of the service, then one pass of the dashboard."""

        self.run(60)
        if self.alive:
            self.vouch()
        deliver: Any = self.slack
        if self.folding:
            deliver = Fold(
                self.slack, state_dir=self.dash.state_dir, load=self.cover, now_us=self.now
            )
            deliver.release()
        board = self.board()
        assert board is not None
        sites = frozenset({"hub", "relay", "alpha", "bravo", "cedar", "delta"})
        self.outcomes.append(
            dash.run_pager(board, self.dash, now_us=self.now, deliver=deliver, sites=sites)
        )

    def vouch(self) -> None:
        self.beat.write_text(
            json.dumps({"name": "incidents", "pid": 1, "connected": True, "ts": self.now / 1e6})
        )

    def minutes(self, count: int) -> None:
        for _ in range(count):
            self.minute()

    def dark(self) -> None:
        self.relay_dies(self.live)
        self.down = {n: self.now for n in RELAY}

    def withheld(self, name: str = "INC-0001") -> list[Any]:
        return self.service.store.withheld(name)


class _Spec:
    def __init__(self, spec: Any, beat: Path) -> None:
        self._spec, self.heartbeat_path = spec, beat

    def __getattr__(self, name: str) -> Any:
        return getattr(self._spec, name)


@pytest.fixture
def both(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Both:
    both = Both(tmp_path, monkeypatch)
    both.minutes(2)
    assert both.pages == []
    return both


def test_a_relay_that_fails_fourteen_times_is_one_thread(both: Both) -> None:
    for _ in range(14):
        both.dark()
        both.minutes(5)
        both.relay_returns(both.live)
        both.minutes(8)
    both.minutes(30)
    assert both.pages == []
    assert len(both.chat.first) == 1 and len(both.incidents) == 1
    assert {t.split()[0] for _, _, t in both.withheld()} >= {"relay-gw", "alpha-gw", "bravo-gw"}
    assert json.loads((both.dash.state_dir / cov.FOLD_STATE_FILE).read_text()) == {
        "first": {}, "withheld": {}, "sent": []
    }  # fmt: skip


def test_without_folding_the_same_day_is_a_flood(both: Both) -> None:
    both.folding = False
    both.dark()
    both.minutes(5)
    both.relay_returns(both.live)
    both.minutes(3)
    assert len(both.pages) > 10


def _same_as_today(both: Both, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    (tmp_path / "plain").mkdir()
    plain = Both(tmp_path / "plain", monkeypatch)
    plain.folding = False
    plain.minutes(2)
    plain.dark()
    plain.minutes(10)
    plain.relay_returns(plain.live)
    plain.minutes(3)
    return plain.pages


@pytest.mark.parametrize("trouble", ["stopped", "disconnected", "paused", "no store", "broken"])
def test_a_service_that_does_not_work_withholds_nothing(
    both: Both, trouble: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if trouble in ("stopped", "disconnected"):
        both.alive = False
        both.beat.unlink()
        if trouble == "disconnected":
            both.beat.write_text(json.dumps(
                {"name": "incidents", "pid": 1, "connected": False, "ts": both.now / 1e6 + 9999}
            ))  # fmt: skip
    elif trouble == "paused":
        both.service.store.pause(True)
    elif trouble == "no store":
        both.config.incidents.db_path = tmp_path / "gone.db"  # type: ignore[union-attr]
    else:
        monkeypatch.setattr(cov.IncidentStore, "recent", _fail)
    both.dark()
    both.minutes(10)
    both.relay_returns(both.live)
    both.minutes(3)
    assert both.pages == _same_as_today(both, tmp_path, monkeypatch)


def _fail(*_args: Any, **_kwargs: Any) -> Any:
    raise sqlite3.OperationalError("disk I/O error")


def test_an_undelivered_incident_withholds_nothing(both: Both) -> None:
    def refuse(_call: int) -> str:
        return "refused"

    both.chat.fail = refuse
    both.dark()
    both.minutes(2)
    assert both.pages == [] and both.outcomes[-1].failed == 0 and both.outcomes[-1].held
    both.minutes(2)
    assert any("relay-gw" in page for page in both.pages) and both.withheld() == []


def test_an_alert_that_cannot_be_recorded_is_sent(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cov.IncidentStore, "withhold", _fail)
    both.dark()
    both.minutes(5)
    assert any("alpha-gw" in page for page in both.pages)


def test_an_unrelated_failure_is_reported(both: Both) -> None:
    both.dark()
    both.minutes(4)
    both.down["cedar-sw"] = both.now
    names = [*NAMES, "cedar-sw"]
    both.board = lambda: _board(both, names)  # type: ignore[method-assign]
    both.minutes(4)
    assert len(both.pages) == 1 and "cedar-sw" in both.pages[0]


def _board(both: Both, names: list[str]) -> Board:
    items = [
        Item(n, n, "red" if n in both.down else "green", since_us=both.down.get(n)) for n in names
    ]
    return Board(both.now - both.now % MINUTE, "green", [Tile("fleet", "green", items, 60)])


def test_a_spare_link_waits_for_its_incident(both: Both) -> None:
    both.down = {"hub-ptp-cedar-05": both.now}
    both.minutes(12)
    assert both.pages == [] and len(both.chat.first) == 1
    both.down = {}
    both.minutes(3)
    assert both.pages == []


def test_a_brief_drop_of_a_spare_link_is_not_a_message(both: Both) -> None:
    both.down = {"hub-ptp-cedar-05": both.now}
    both.minutes(3)
    both.down = {}
    both.minutes(10)
    assert both.pages == [] and both.chat.first == []


def test_what_stays_down_after_the_incident_is_reported(both: Both) -> None:
    names = [*NAMES, "alpha-sw"]
    both.board = lambda: _board(both, names)  # type: ignore[method-assign]
    both.dark()
    both.down["alpha-sw"] = both.now
    both.minutes(10)
    both.relay_returns(both.live)
    both.down = {"alpha-sw": both.now}
    both.minutes(15)
    assert both.pages == []
    both.minutes(12)
    assert len(both.pages) == 1 and "alpha-sw" in both.pages[0]
    both.minutes(5)
    both.down = {}
    both.minutes(2)
    assert len(both.pages) == 2 and "recovered" in both.pages[1]


def test_a_service_that_dies_repeats_nothing_but_reports_recovery(both: Both) -> None:
    both.dark()
    both.minutes(5)
    both.alive = False
    both.now += 5 * MINUTE
    both.minutes(3)
    assert both.pages == []
    both.relay_returns(both.live)
    both.minutes(2)
    assert both.pages and all("recovered" in page for page in both.pages)


def test_a_pause_brings_single_alerts_back_during_an_incident(both: Both) -> None:
    names = [*NAMES, "alpha-sw"]
    both.board = lambda: _board(both, names)  # type: ignore[method-assign]
    both.dark()
    both.minutes(5)
    assert both.pages == []
    both.service.store.pause(True)
    both.down["alpha-sw"] = both.now
    both.minutes(4)
    assert len(both.pages) == 1 and "alpha-sw" in both.pages[0]


def test_loss_of_sight_is_told_once(both: Both) -> None:
    both.home_red = True
    both.explained = "hub is offline: its internet or its power"
    both.minutes(12)
    assert both.service.status.mode == BLIND
    assert len(both.chat.first) == 1 and both.pages == []
    both.home_red = False
    both.minutes(5)
    assert both.pages == []


def test_slack_failing_is_still_a_delivery_failure(both: Both) -> None:
    both.slack_ok = False
    both.down = {"bravo-st-shed-05": both.now}
    both.minutes(4)
    assert both.outcomes[-1].failed == 1 and both.outcomes[-1].pending == 1
    both.slack_ok = True
    both.minute()
    assert len(both.pages) == 1


def test_a_mixed_event_sends_only_what_was_not_told(both: Both, tmp_path: Path) -> None:
    class Partly(Cover):
        def verdict(self, label: str, age_us: int) -> Verdict:
            return Verdict(WITHHOLD, "INC-0001") if label == "a" else Verdict(SEND)

        def record(self, *args: Any) -> None:
            noted.append(args)

    noted: list[Any] = []
    fold = Fold(both.slack, state_dir=tmp_path / "x", load=lambda: Partly(True), now_us=1)
    (tmp_path / "x").mkdir()
    members = tuple(PagerMember("fleet", f"fleet|{n}", n, "down") for n in "abc")
    event = PagerEvent("e", "red", "mass", 1, members, signal="fleet", total=9)
    assert fold(event) == (True, None)
    assert both.pages == ["🔴 dash: fleet — 2/9 red (b, c)"] and noted[0][3] == ["a down"]
    ping = replace(event, members=(PagerMember("ping", "ping|a", "a", "down"),), scope="item")
    assert fold(ping) == (True, None) and len(both.pages) == 2


def test_the_wait_is_bounded(both: Both) -> None:
    cover = both.cover()
    assert cover.working
    assert cover.verdict("cedar-gw", 119 * SECOND).action == HOLD
    assert cover.verdict("cedar-gw", 120 * SECOND).action == SEND
    assert cover.verdict("nowhere", 0).action == SEND
    cover.blind = "blind:1"
    assert cover.verdict("cedar-gw", 479 * SECOND).action == HOLD
    assert cover.verdict("cedar-gw", 480 * SECOND).action == SEND


@pytest.mark.parametrize("stage", ["silent", "alongside"])
def test_other_stages_withhold_nothing(both: Both, stage: str) -> None:
    both.dark()
    both.minutes(5)
    both.config.incidents.stage = stage  # type: ignore[union-attr]
    assert not both.cover().working


def _finding(both: Both, device: str, source: str, extra: str | None = None) -> WatchFinding:
    now = datetime.fromtimestamp(both.now / 1e6, UTC)
    start = datetime.fromtimestamp((both.now - HOUR) / 1e6, UTC)
    return WatchFinding(
        "", now, device, start, now, "warning", "high", f"{device} {extra}", "", [], source,
        dedup_extra=extra,
    )  # fmt: skip


def test_the_watcher_leaves_out_what_was_told(both: Both) -> None:
    both.dark()
    both.minutes(5)
    link = "relay-ptp-alpha-60 ↔ alpha-ptp-relay-60"
    findings = [
        _finding(both, "alpha-gw", "reachability"),
        _finding(both, link, "uisp-links", "x:down"),
        _finding(both, link, "uisp-links", "x:signal"),
        _finding(both, "alpha-gw", "health"),
        _finding(both, "relay-gw", "llm"),
        _finding(both, "cedar-gw", "reachability"),
    ]
    now = datetime.fromtimestamp(both.now / 1e6, UTC)
    assert watch._fold_findings(both.config, findings, now=now) == findings[2:]
    assert [s for _, s, _ in both.withheld()].count("watcher") == 2
    told = watch._told_incidents(both.config, now=now)
    assert "relay is down; behind it: alpha, bravo" in told and "Do report everything else" in told
    both.alive = False
    both.beat.unlink()
    assert watch._fold_findings(both.config, findings, now=now) == findings
    assert watch._told_incidents(both.config, now=now) == ""
