"""Feature 139: is the Socket Mode session really up, and the outage clock (contract L1–L7)."""

from __future__ import annotations

import logging

import pytest

from obi.slack import liveness
from obi.slack.liveness import PONG_STALE_AFTER, ConnectionWatch, SessionProbe


class _Session:
    def __init__(self, last_ping_pong_time: float | None) -> None:
        self.last_ping_pong_time = last_ping_pong_time


class _Client:
    def __init__(self, *, connected: bool, session: object | None = None) -> None:
        self._connected = connected
        self.current_session = session

    def is_connected(self) -> bool:
        return self._connected


NOW = 1_800_000_000.0  # a wall-clock instant; the SDK stamps keepalive replies with time.time()


def test_inactive_session_is_not_connected() -> None:
    # The 2026-11-19 shape: the process held no socket to Slack at all.
    assert SessionProbe(_Client(connected=False))(NOW) is False
    # …even if a stale session object still carries a recent-looking reply time.
    client = _Client(connected=False, session=_Session(NOW - 1))
    assert SessionProbe(client)(NOW) is False


def test_active_session_is_judged_on_keepalive_recency() -> None:
    fresh = _Client(connected=True, session=_Session(NOW - PONG_STALE_AFTER))
    assert SessionProbe(fresh)(NOW) is True
    # Open but silent: the SDK's monitor should have closed it; if it did not, we still notice.
    silent = _Client(connected=True, session=_Session(NOW - PONG_STALE_AFTER - 0.1))
    assert SessionProbe(silent)(NOW) is False


def test_a_session_that_never_gets_a_first_reply_stops_counting_as_connected() -> None:
    # Review finding: the handshake succeeds and then nothing is ever heard. The SDK's own
    # stale check needs a first reply, so it would call this session healthy forever.
    client = _Client(connected=True, session=_Session(None))
    probe = SessionProbe(client)
    assert probe(NOW) is True  # just connected: give the first reply time to arrive
    assert probe(NOW + PONG_STALE_AFTER) is True
    assert probe(NOW + PONG_STALE_AFTER + 0.1) is False
    assert probe(NOW + 3600) is False


def test_a_new_session_gets_its_own_first_reply_allowance() -> None:
    client = _Client(connected=True, session=_Session(None))
    probe = SessionProbe(client)
    assert probe(NOW) is True
    assert probe(NOW + 60) is False
    client.current_session = _Session(None)  # the SDK reconnected: a different session object
    assert probe(NOW + 61) is True
    client.current_session.last_ping_pong_time = NOW + 62
    assert probe(NOW + 200) is False  # …and it too is judged on recency once it has replied
    client.current_session.last_ping_pong_time = NOW + 199
    assert probe(NOW + 200) is True


def test_a_reply_time_on_an_unknown_time_base_defers_to_the_sdk() -> None:
    # If an SDK upgrade stamped replies with a monotonic clock, comparing against wall-clock
    # time would read every session as stale and restart a healthy listener every two minutes.
    client = _Client(connected=True, session=_Session(12_345.6))
    assert SessionProbe(client)(NOW) is True


def test_a_failing_check_is_not_connected() -> None:
    class _Broken:
        current_session = None

        def is_connected(self) -> bool:
            raise RuntimeError("sdk internals changed")

    assert SessionProbe(_Broken())(NOW) is False
    garbage = _Client(connected=True, session=_Session("not-a-time"))  # type: ignore[arg-type]
    assert SessionProbe(garbage)(NOW) is False


def test_watch_reports_each_transition_once() -> None:
    watch = ConnectionWatch(grace=120.0)
    assert watch.connected is True
    assert watch.observe(True, 0.0) is None
    assert watch.observe(False, 5.0) == "lost"
    assert watch.observe(False, 10.0) is None
    assert watch.connected is False
    assert watch.down_for(25.0) == 20.0
    assert watch.observe(True, 30.0) == "restored"
    assert watch.last_outage_s == 25.0
    assert watch.observe(True, 35.0) is None
    assert watch.down_for(40.0) == 0.0


def test_watch_expires_only_past_the_grace() -> None:
    watch = ConnectionWatch(grace=120.0)
    assert watch.expired(1_000.0) is False  # connected: never expired
    watch.observe(False, 100.0)
    assert watch.expired(219.9) is False
    assert watch.expired(220.0) is False  # exactly the grace is still tolerated
    assert watch.expired(220.1) is True


def test_watch_grace_restarts_after_a_restoration() -> None:
    watch = ConnectionWatch(grace=120.0)
    watch.observe(False, 0.0)
    watch.observe(True, 110.0)
    watch.observe(False, 115.0)
    # 225 s after the FIRST loss, but only 110 s into this one.
    assert watch.expired(225.0) is False
    assert watch.expired(235.1) is True


def test_hard_exit_ends_the_process_with_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    codes: list[int] = []
    monkeypatch.setattr(liveness.os, "_exit", codes.append)
    liveness.hard_exit(liveness.EXIT_CONNECTION_LOST)
    assert codes == [4]


def test_exit_code_is_distinct_from_startup_failures() -> None:
    assert liveness.EXIT_CONNECTION_LOST not in (0, 2, 3)


def test_the_installed_sdk_still_has_the_attributes_the_check_reads() -> None:
    # SessionProbe reads SDK internals defensively (a missing attribute degrades to
    # "judge on is_connected() alone"). This pins them so an SDK upgrade that renames one
    # fails here instead of silently dropping the keepalive-recency half of the check.
    from slack_sdk.socket_mode.builtin.client import SocketModeClient
    from slack_sdk.socket_mode.builtin.connection import Connection

    connection = Connection(url="wss://example.invalid/", logger=logging.getLogger("obi_test_sdk"))
    assert connection.last_ping_pong_time is None
    assert connection.is_active() is False
    # The reply stamp is the ping's send time, taken from time.time() — the probe's time base.
    import inspect

    assert "time.time()" in inspect.getsource(Connection.check_state)

    client = SocketModeClient(app_token="xapp-test")  # constructing never connects
    try:
        assert client.current_session is None
        assert client.is_connected() is False
        assert SessionProbe(client)(NOW) is False
    finally:
        client.close()
