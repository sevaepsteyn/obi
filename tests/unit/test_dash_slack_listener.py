"""Unit (feature 141): the dash watches the Slack listener — the ``slack-listener`` pipeline item.

The pure judge over every beacon verdict (contract S1–S7, thresholds at the edge), the
collector over a real beacon file in tmp (lazy launchd check, never raises), the ``[slack]``
gate, and the unchanged pager turning a red item into one page and one recovery.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from obi.core import dash
from obi.core.config import DashPagerSettings, DashSettings
from obi.core.dash import SLACK_DOWN_PAGE_AFTER_S as T
from obi.core.dash import Board, Item, Tile, judge_slack_listener
from obi.core.service import HEARTBEAT_STALE_AFTER, SlackLiveness

NOW_US = 1_787_000_000_000_000
NOW_S = NOW_US / 1_000_000
MIN_US = 60_000_000


def _judge(state: str, *, age: float | None = 5.0, down: float | None = None, loaded=True):
    return judge_slack_listener(SlackLiveness(state=state, age_s=age, down_s=down), loaded=loaded)


# --- the judge (pure) ----------------------------------------------------------------------------


def test_threshold_sits_above_139_self_recovery() -> None:
    from obi.slack.liveness import DRAIN_TIMEOUT, RECONNECT_GRACE

    assert T > RECONNECT_GRACE + DRAIN_TIMEOUT + 60  # + launchd restart throttle, with margin


def test_s1_connected_is_green() -> None:
    feed = _judge("connected")
    assert (feed.name, feed.state, feed.detail) == ("slack-listener", "green", "connected")


@pytest.mark.parametrize(("down", "state"), [(30.0, "yellow"), (T - 1, "yellow"), (T, "red")])
def test_s2_s3_running_but_disconnected(down: float, state: str) -> None:
    feed = _judge("disconnected", down=down)
    assert feed.state == state
    if state == "yellow":
        assert feed.detail.startswith("reconnecting for ")
    else:
        assert feed.detail == "not connected for 5m — check: obi slack status"


@pytest.mark.parametrize("verdict", ["wedged", "disconnected"])
@pytest.mark.parametrize(("age", "state"), [(60.0, "yellow"), (T - 1, "yellow"), (T, "red")])
def test_s4_s5_stale_beacon(verdict: str, age: float, state: str) -> None:
    feed = _judge(verdict, age=age, down=None)
    assert feed.state == state
    if state == "red":
        assert feed.detail.startswith("down — no heartbeat for ")
        assert "obi slack status" in feed.detail


def test_s5_month_long_outage_reads_in_days() -> None:
    feed = _judge("wedged", age=32 * 86400.0)
    assert feed.state == "red" and "32d" in feed.detail


@pytest.mark.parametrize("verdict", ["wedged", "disconnected"])
def test_s6_deliberate_stop_never_red(verdict: str) -> None:
    feed = _judge(verdict, age=10 * 86400.0, down=None, loaded=False)
    assert feed.state == "yellow" and feed.detail.startswith("stopped")


def test_s6_loaded_is_ignored_for_a_fresh_beacon() -> None:
    # a fresh beacon proves the process runs (e.g. a foreground `obi slack run`)
    assert _judge("disconnected", down=T + 1, loaded=False).state == "red"


def test_s7_never_reported_is_yellow() -> None:
    feed = _judge("unknown", age=None)
    assert feed.state == "yellow" and "never reported" in feed.detail


# --- the collector (beacon file + lazy launchd check) -------------------------------------------


def _beacon(path: Path, *, connected: bool, age: float, since_age: float | None = None) -> Path:
    record = {"name": "slack", "pid": 4242, "connected": connected, "ts": NOW_S - age}
    if since_age is not None:
        record["since"] = NOW_S - since_age
    path.write_text(json.dumps(record))
    return path


class _Loaded:
    def __init__(self, value: bool = True, *, raises: bool = False) -> None:
        self.value = value
        self.raises = raises
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        if self.raises:
            raise RuntimeError("launchctl exploded")
        return self.value


def _collect(path: Path, loaded: _Loaded):
    return dash._slack_listener_feed(now_s=NOW_S, heartbeat_path=path, loaded_check=loaded)


def test_collector_healthy_never_asks_launchd(tmp_path: Path) -> None:
    loaded = _Loaded()
    feed = _collect(_beacon(tmp_path / "b.json", connected=True, age=3.0), loaded)
    assert feed.state == "green" and loaded.calls == 0


def test_collector_reconnecting_never_asks_launchd(tmp_path: Path) -> None:
    loaded = _Loaded(False)
    beacon = _beacon(tmp_path / "b.json", connected=False, age=3.0, since_age=T + 30)
    feed = _collect(beacon, loaded)
    assert feed.state == "red" and loaded.calls == 0


def test_collector_missing_and_corrupt_beacon_are_never_reported(tmp_path: Path) -> None:
    loaded = _Loaded()
    assert _collect(tmp_path / "absent.json", loaded).detail.startswith("never reported")
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json")
    assert _collect(corrupt, loaded).state == "yellow"
    assert loaded.calls == 0


def test_collector_stale_beacon_asks_launchd(tmp_path: Path) -> None:
    beacon = _beacon(tmp_path / "b.json", connected=True, age=HEARTBEAT_STALE_AFTER + T)
    loaded = _Loaded(True)
    assert _collect(beacon, loaded).state == "red" and loaded.calls == 1
    assert _collect(beacon, _Loaded(False)).detail.startswith("stopped")


def test_collector_stopped_beacon_reads_stopped_not_red(tmp_path: Path) -> None:
    # `obi slack stop` writes connected=false and then nothing more — the beacon ages
    beacon = _beacon(tmp_path / "b.json", connected=False, age=3 * 86400.0, since_age=3 * 86400.0)
    assert _collect(beacon, _Loaded(False)).state == "yellow"


def test_collector_launchd_failure_judges_from_the_beacon(tmp_path: Path) -> None:
    beacon = _beacon(tmp_path / "b.json", connected=True, age=T + 60)
    assert _collect(beacon, _Loaded(raises=True)).state == "red"


# --- the [slack] gate in collect_pipeline_feeds -------------------------------------------------


def _config(tmp_path: Path, *, slack: bool):
    from obi.core.config import load_config

    text = f'[logs]\ndb_path = "{tmp_path}/logs.db"\n[dash]\nstate_dir = "{tmp_path}/dash"\n'
    if slack:
        text += '[slack]\nbot_token = "xoxb-test"\napp_token = "xapp-test"\nallowlist = ["U1"]\n'
    path = tmp_path / "config.toml"
    path.write_text(text)
    path.chmod(0o600)
    return load_config(path)


@pytest.mark.parametrize("slack", [True, False])
def test_item_only_when_slack_configured(tmp_path: Path, monkeypatch, slack: bool) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(dash, "_slack_listener_loaded", lambda: pytest.fail("launchd asked"))
    config = _config(tmp_path, slack=slack)
    assert config.dash is not None
    names = {f.name for f in dash.collect_pipeline_feeds(config, config.dash, now_us=NOW_US)}
    assert ("slack-listener" in names) is slack


# --- end to end through the unchanged evaluator + pager -----------------------------------------


def _board(slack_state: str, detail: str, *, now_us: int) -> Board:
    feeds = [
        dash.PipelineFeed(name=n, age_s=30.0, stale_after_s=960.0)
        for n in ("metrics", "logs-sync", "dash")
    ]
    feeds.append(
        dash.PipelineFeed(
            name="slack-listener", age_s=None, stale_after_s=T, state=slack_state, detail=detail
        )
    )
    pipeline = dash._eval_pipeline(feeds, now_us=now_us)
    tiles = [pipeline] + [
        Tile(
            signal=s,
            state="green",
            items=[Item(key="ok", label="ok", state="green")],
            cadence_s=60,
        )
        for s in dash.SIGNALS
        if s != "pipeline"
    ]
    return Board(generated_at_us=now_us, state=pipeline.state, tiles=tiles)


def test_red_pages_once_and_recovers_once(tmp_path: Path) -> None:
    settings = DashSettings(state_dir=tmp_path / "dash", pager=DashPagerSettings(enabled=True))
    sent: list[str] = []

    def deliver(event: dash.PagerEvent) -> tuple[bool, str | None]:
        sent.append(dash.format_slack_page(event))
        return True, None

    def cycle(state: str, detail: str, minute: int) -> None:
        now = NOW_US + minute * MIN_US
        dash.run_pager(_board(state, detail, now_us=now), settings, now_us=now, deliver=deliver)

    cycle("green", "connected", 0)  # first run seeds silently
    cycle("yellow", "no heartbeat for 2m", 1)  # yellow never pages
    assert sent == []
    red = "down — no heartbeat for 5m — check: obi slack status"
    cycle("red", red, 2)
    cycle("red", red, 3)  # one page per continuous red
    assert len(sent) == 1
    assert "pipeline: slack-listener" in sent[0] and "no heartbeat" in sent[0]
    cycle("green", "connected", 4)
    assert len(sent) == 2 and "slack-listener" in sent[1]
