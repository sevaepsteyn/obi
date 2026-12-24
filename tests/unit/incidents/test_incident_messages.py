"""Feature 148: one thread per incident, sent once, whatever fails on the way."""

from __future__ import annotations

import itertools
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core import dash
from obi.core.config import ConfigError, load_config
from obi.core.incidents import render
from obi.core.incidents import service as svc
from obi.core.incidents.engine import HOUR, MINUTE, SECOND
from obi.core.incidents.sender import MAX_PER_HOUR, Refused, Unknown
from obi.core.incidents.service import IncidentService
from obi.core.incidents.store import IncidentStore
from obi.slack.incidents import SlackIncidents
from tests.unit.incidents.test_incident_rules import NAMES
from tests.unit.incidents.test_incident_service import World, _config


class Chat:
    """A stand-in for Slack. ``fail`` decides, per call, what goes wrong."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.edits = 0
        self.fail: Any = lambda _call: None
        self.calls = 0

    def _trouble(self, *, after: bool) -> None:
        kind = self.fail(self.calls)
        if kind == "refused" and not after:
            raise Refused("ratelimited")
        if kind == "lost" and not after:
            raise Unknown("timeout before it arrived")
        if kind == "unheard" and after:
            raise Unknown("timeout after it arrived")
        if kind == "crash" and after:
            raise SystemExit("killed")

    def post(self, text: str, key: str, thread: str | None = None) -> str:
        self.calls += 1
        self._trouble(after=False)
        if thread is not None and not any(m["ts"] == thread for m in self.messages):
            raise Refused("thread_not_found", gone=True)
        ts = f"{len(self.messages) + 1}.0"
        self.messages.append({"ts": ts, "text": text, "key": key, "thread": thread})
        self._trouble(after=True)
        return ts

    def edit(self, ts: str, text: str) -> None:
        self.calls += 1
        self._trouble(after=False)
        for message in self.messages:
            if message["ts"] == ts:
                message["text"], self.edits = text, self.edits + 1
                return
        raise Refused("message_not_found", gone=True)

    def find(self, key: str, thread: str | None = None) -> str | None:
        self.calls += 1
        self._trouble(after=False)
        return next(
            (m["ts"] for m in self.messages if m["key"] == key and m["thread"] == thread), None
        )

    @property
    def first(self) -> list[str]:
        return [m["text"] for m in self.messages if m["thread"] is None]

    @property
    def replies(self) -> list[str]:
        return [m["text"] for m in self.messages if m["thread"] is not None]


class Told(World):
    def __init__(self, tmp_path: Path) -> None:
        self.chat = Chat()
        super().__init__(tmp_path, stage="alongside")

    def make(self) -> IncidentService:
        made = super().make()
        return IncidentService(
            self.settings, made.store, home="hub", tz=UTC, logs=made.logs, board=self.board,
            lines=self.lines, maintenance=lambda: self.maintenance,
            explain=lambda: self.explained, audit=self.audited.append, messenger=self.chat,
        )  # fmt: skip

    def run(self, seconds: float, step: int = 10) -> list[Any]:
        end = self.now + int(seconds * SECOND)
        while self.now < end:
            self.now = min(self.now + step * SECOND, end)
            self.service.cycle(self.now)
            try:
                self.service.send(self.now)
            except SystemExit:
                self.restart()
        return []

    def restart(self) -> None:
        self.service.store.close()
        self.service = self.make()
        self.service.start(self.now)

    def relay_dies(self, send: Any) -> None:
        self.down = {n: self.now for n in NAMES if n.startswith("relay-")}  # ping sees it too
        super().relay_dies(send)

    def relay_returns(self, send: Any) -> None:
        self.down = {}
        super().relay_returns(send)

    def outage(self, minutes: float = 60) -> None:
        self.relay_dies(self.live)
        self.run(minutes * 60, step=20)
        self.relay_returns(self.live)
        self.run(1800, step=20)


@pytest.fixture
def world(tmp_path: Path) -> Told:
    world = Told(tmp_path)
    world.run(60)
    return world


def test_an_outage_is_one_thread(world: Told) -> None:
    died = world.now
    world.relay_dies(world.live)
    world.run(60, step=2)
    (text,) = world.chat.first
    assert text.startswith(":red_circle: *relay is down* since ")
    assert "Cut off behind it: alpha, bravo" in text and "INC-0001" in text
    assert world.chat.replies == []
    world.run(50 * 60)
    world.relay_returns(world.live)
    world.run(1800)
    (text,) = world.chat.first
    assert text.startswith(":white_check_mark: *relay was down* ") and "min)" in text
    (back,) = world.chat.replies
    assert back.startswith(":white_check_mark: Back after 5")
    sent = [r for r in world.audited if r.action == "incident_message"]
    assert len(sent) == 2 and world.now > died


def test_the_first_message_leaves_within_a_minute(world: Told) -> None:
    world.relay_dies(world.live)
    world.run(60, step=2)
    assert len(world.chat.first) == 1


def test_a_logged_cause_is_a_reply_and_an_edit(world: Told) -> None:
    world.relay_dies(world.live)
    world.run(600)
    world.relay_returns(world.live)
    boot = "router rebooted without proper shutdown, probably power outage"
    world.live("relay-gw", "system,error,critical", boot)
    world.run(1200)
    assert any("Logged cause: power loss" in r for r in world.chat.replies)
    assert "Logged cause: power loss" in world.chat.first[0]


def test_news_that_waited_arrives_as_one_message(world: Told) -> None:
    world.chat.fail = lambda _n: "lost"
    world.outage(minutes=90)
    assert world.chat.messages == []
    assert world.service.store.waiting_since() is not None
    world.chat.fail = lambda _n: None
    world.run(600)
    (only,) = world.chat.messages
    assert only["text"].startswith(":white_check_mark: *relay was down*")
    assert world.service.store.waiting_since() is None


@pytest.mark.parametrize("kind", ["refused", "lost", "unheard", "crash"])
@pytest.mark.parametrize("at", range(1, 7))
def test_a_failure_at_any_call_neither_loses_nor_repeats(world: Told, kind: str, at: int) -> None:
    world.chat.fail = lambda n: kind if n == at else None
    world.outage()
    assert len(world.chat.first) == 1, world.chat.messages
    assert world.chat.first[0].startswith(":white_check_mark:")
    assert sum("Back after" in r for r in world.chat.replies) == 1


def test_every_second_call_failing_still_ends_well(world: Told) -> None:
    kinds = itertools.cycle(["unheard", None, "crash", None, "lost", None])
    plan: dict[int, Any] = {}
    world.chat.fail = lambda n: plan.setdefault(n, next(kinds))
    world.outage()
    world.run(1800)
    keys = [m["key"] for m in world.chat.messages]
    assert len(world.chat.first) == 1 and len(keys) == len(set(keys))


def test_many_finished_incidents_become_one_summary(world: Told) -> None:
    world.chat.fail = lambda _n: "lost"
    for _ in range(5):
        world.outage(minutes=20)
        world.run(3 * 3600, step=60)
    world.chat.fail = lambda _n: None
    world.relay_dies(world.live)
    world.run(600)
    summary = [t for t in world.chat.first if "came and went" in t]
    assert len(summary) == 1 and "5 incidents" in summary[0] and summary[0].count("INC-") == 5
    assert len(world.chat.first) == 2  # and the one that is open now
    assert "6th time in 30 days" in world.chat.first[1]


def test_a_deleted_message_is_replaced_by_the_next_news(world: Told) -> None:
    world.relay_dies(world.live)
    world.run(600)
    world.chat.messages.clear()
    world.relay_returns(world.live)
    world.run(1200)
    (text,) = world.chat.first
    assert text.startswith(":white_check_mark: *relay was down*")


def test_a_flood_is_held(world: Told) -> None:
    for _ in range(MAX_PER_HOUR):
        world.service.store.conn.execute("INSERT INTO sent (at_us) VALUES (?)", (world.now,))
    world.relay_dies(world.live)
    world.run(1800)
    assert world.chat.messages == []
    world.run(2400)
    assert len(world.chat.first) == 1


def test_pause_records_but_sends_nothing_even_later(world: Told) -> None:
    world.service.store.pause(True)
    world.outage(minutes=20)
    world.service.store.pause(False)
    world.run(600)
    assert world.chat.calls == 0 and len(world.incidents) == 1
    assert {s for *_, s in world.service.store.effects("INC-0001")} <= {"paused", "silent"}


def test_going_back_to_silent_withdraws_what_waits(world: Told) -> None:
    world.chat.fail = lambda _n: "lost"
    world.relay_dies(world.live)
    world.run(120)
    silent = World.make(world)
    silent.start(world.now)
    assert silent.sender is None and silent.store.pending() == {}


def test_a_broken_sender_does_not_stop_recording(world: Told) -> None:
    def broken(_now: int) -> None:
        raise RuntimeError("bug")

    assert world.service.sender is not None
    world.service.sender.turn = broken  # type: ignore[method-assign]
    world.relay_dies(world.live)
    world.run(120)
    assert len(world.incidents) == 1


def test_loss_of_sight_is_told_once_and_closed_by_an_edit(world: Told) -> None:
    world.explained = "hub is offline: its internet or its power"
    world.home_red = True
    world.run(240)
    assert world.chat.messages == []
    world.run(900)
    (text,) = world.chat.first
    assert "I can't see the network" in text and "hub is offline" in text
    world.home_red = False
    world.run(60)
    world.stored("cedar-gw", "system,info", "all well")
    world.run(120)
    (text,) = world.chat.first
    assert "I could not see the network" in text


def test_obi_having_been_offline_itself_is_not_news(world: Told) -> None:
    world.home_red = True  # explained as "obi has no internet"
    world.run(1200)
    world.home_red = False
    world.run(900)
    world.now += 3 * HOUR  # and asleep
    world.run(1200)
    assert world.chat.messages == []


# --- words ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hours", "expected"),
    [
        ([(7, 44), (7, 40), (7, 52), (8, 5)], "07:50"),
        ([(23, 50), (0, 10), (0, 0)], "00:00"),
        ([(2, 0), (9, 0), (16, 0), (21, 0)], None),
        ([(7, 44), (7, 40)], None),
    ],
)
def test_the_usual_return(hours: list[tuple[int, int]], expected: str | None) -> None:
    ends = [
        int(datetime(2026, 12, 1 + n, h, m, tzinfo=UTC).timestamp() * 1e6)
        for n, (h, m) in enumerate(hours)
    ]
    assert render.Recurrence(tuple(ends)).usual_return(UTC) == expected


def test_device_text_cannot_mention_or_format() -> None:
    assert render.escape("<!channel> *x* <@U1>\n`y`") == "&lt;!channel&gt; x &lt;@U1&gt; y"


@pytest.mark.parametrize(
    ("minutes", "text"), [(0.2, "1 min"), (59, "59 min"), (60, "1 h"), (537, "8 h 57 min")]
)
def test_durations(minutes: float, text: str) -> None:
    assert render.duration(int(minutes * MINUTE)) == text
    assert render.duration(50 * HOUR) == "2 days 2 h"


# --- the Slack adapter ---------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"error": code}


def test_the_adapter_only_writes_to_the_operators_direct_messages() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def method(name: str, answer: Any) -> Any:
        return lambda **kw: calls.append((name, kw)) or answer

    page = {"messages": [{"ts": "1.0"}], "response_metadata": {"next_cursor": "c"}}
    web = SimpleNamespace(
        conversations_open=method("open", {"channel": {"id": "D1"}}),
        chat_postMessage=method("post", {"ts": "9.9"}),
        conversations_history=method("history", page),
    )
    slack = SlackIncidents(web, "the-operator")
    assert slack.post("hi", "open:INC-0001:1") == "9.9"
    assert calls[0] == ("open", {"users": ["the-operator"]})
    assert calls[1][1]["channel"] == "D1"
    assert calls[1][1]["metadata"]["event_payload"] == {"key": "open:INC-0001:1"}
    assert slack.find("open:INC-0001:1") is None
    page["messages"].append(  # type: ignore[attr-defined]
        {"ts": "9.9", "metadata": {"event_payload": {"key": "open:INC-0001:1"}}}
    )
    assert slack.find("open:INC-0001:1") == "9.9"


@pytest.mark.parametrize(
    ("error", "kind"),
    [(ApiError("ratelimited"), Refused), (ApiError("internal_error"), Unknown),
     (TimeoutError(), Unknown)],
)  # fmt: skip
def test_only_a_clear_refusal_counts_as_not_sent(error: Exception, kind: type[Exception]) -> None:
    def fail(**_kw: Any) -> None:
        raise error

    web = SimpleNamespace(
        conversations_open=lambda **_k: {"channel": {"id": "D1"}},
        chat_postMessage=fail, conversations_history=fail,
    )  # fmt: skip
    slack = SlackIncidents(web, "the-operator")
    with pytest.raises(kind):
        slack.post("hi", "k")
    with pytest.raises(Unknown):  # failing to look never means "not there"
        slack.find("k")


# --- settings, dashboard, commands ---------------------------------------------------------------


def test_alongside_needs_slack(tmp_path: Path) -> None:
    text = '[incidents]\nhome_site = "hub"\nstage = "alongside"\n'
    with pytest.raises(ConfigError, match="needs \\[slack\\]"):
        load_config(_config(tmp_path, text))


def test_silent_never_builds_a_messenger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SlackIncidents, "from_config", lambda _c: pytest.fail("built"))
    text = f'[incidents]\nhome_site = "hub"\ndb_path = "{tmp_path}/incidents.db"\n'
    path = _config(tmp_path, text)
    assert svc.build(load_config(path), path).sender is None


def test_the_dashboard_says_what_it_is_doing() -> None:
    from obi.core.service import SlackLiveness

    now = time.time()
    live = SlackLiveness(state="connected", age_s=1.0)
    now_us = int(now * 1e6)

    def said(**status: Any) -> tuple[str | None, str]:
        feed = dash.judge_incident_service(live, {"stage": "alongside", **status}, now_us=now_us)
        return feed.state, feed.detail

    assert said() == ("green", "sending messages")
    assert said(paused=True) == ("green", "messages paused")
    state, detail = said(waiting_since=now_us - 20 * MINUTE)
    assert state == "yellow" and "undelivered" in detail


def test_pause_resume_and_saved_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    db = tmp_path / "incidents.db"
    path = _config(tmp_path, f'[incidents]\nhome_site = "hub"\ndb_path = "{db}"\n')
    for command, expected in (("pause", True), ("resume", False)):
        result = CliRunner().invoke(app, ["incidents", command, "--scope", str(path)])
        assert result.exit_code == 0, result.output
        assert IncidentStore(db).paused is expected


def test_past_outages_from_a_replay_count(world: Told) -> None:
    store = world.service.store
    world.outage(minutes=20)
    (incident,) = world.incidents
    assert store.recurrence(incident).returns_us == ()
    earlier = [
        SimpleNamespace(
            origin_kind="site", origin="relay", announced_us=1, merged_into=None,
            first_us=incident.first_us - n * 24 * HOUR,
            recovered_us=incident.first_us - n * 24 * HOUR + HOUR,
        )
        for n in (1, 2, 40)
    ]  # fmt: skip
    assert store.remember_past(earlier) == 3  # type: ignore[arg-type]
    assert len(store.recurrence(incident).returns_us) == 2
