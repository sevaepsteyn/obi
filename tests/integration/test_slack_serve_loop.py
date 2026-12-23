"""Feature 139: the listener's watched serve loop (contract L1–L5, G1, and the beacon wiring).

The loop is driven without sleeping: a fake stop event advances a fake clock by the poll
interval on every ``wait()``, and a scripted probe says whether the connection is "working".
"""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest

from obi.core import service as svc
from obi.core.config import Secret, SlackSettings
from obi.slack.listener import SlackListener
from obi.slack.liveness import EXIT_CONNECTION_LOST
from tests.fakes import chat_config, chat_runtime, text_response

POLL = 5.0
GRACE = 120.0


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Stop:
    """``threading.Event`` stand-in: each wait is one poll tick; stops after ``stop_after``."""

    def __init__(self, clock: _Clock, *, stop_after: int | None = None) -> None:
        self._clock = clock
        self._stop_after = stop_after
        self.waits = 0

    def wait(self, timeout: float | None = None) -> bool:
        if self._stop_after is not None and self.waits >= self._stop_after:
            return True
        self.waits += 1
        self._clock.now += timeout or 0.0
        return False


def _script(states: str) -> Callable[[], bool]:
    """A probe answering from ``states`` ('U' up / 'D' down), repeating the last one forever."""

    remaining = list(states)

    def probe() -> bool:
        state = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return state == "U"

    return probe


def _listener(tmp_path: Path, heartbeat: svc.Heartbeat | None = None) -> SlackListener:
    config = dataclasses.replace(
        chat_config(tmp_path),
        slack=SlackSettings(
            bot_token=Secret("xoxb-test"), app_token=Secret("xapp-test"), allowlist=["U_OP"]
        ),
    )
    runtime = chat_runtime(config, responses=[text_response("x")])
    return SlackListener(config, runtime, heartbeat)


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self) -> list[str]:
        return [r.getMessage() for r in self.records]


@pytest.fixture
def obi_log() -> Iterator[_Records]:
    # Attach directly: the obi logger stops propagating once any test has run setup_logging().
    logger = logging.getLogger("obi")
    handler = _Records()
    saved = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved)


def _serve(
    listener: SlackListener,
    states: str,
    *,
    stop_after: int | None = None,
    pending: Callable[[], list[Future[Any]]] = list,
    drain: float = 60.0,
) -> tuple[int, _Stop]:
    clock = _Clock()
    stop = _Stop(clock, stop_after=stop_after)
    code = listener._serve(
        probe=_script(states),
        stop=stop,
        pending=pending,
        poll=POLL,
        grace=GRACE,
        drain=drain,
        clock=clock,
    )
    return code, stop


def test_outage_longer_than_the_grace_exits_for_restart(tmp_path: Path, obi_log: _Records) -> None:
    code, stop = _serve(_listener(tmp_path), "UUD")  # up, up, then down for good

    assert code == EXIT_CONNECTION_LOST
    # Lost at check 3 (t=15). The grace tolerates t=135 exactly; check 28 (t=140) exits (L1).
    assert stop.waits == 28
    assert obi_log.messages() == [
        "slack connection lost",
        "slack connection not restored; exiting for supervisor restart",
    ]
    exiting = obi_log.records[-1]
    assert exiting.levelno == logging.ERROR
    assert exiting.down_s == 125.0 and exiting.grace_s == GRACE  # type: ignore[attr-defined]
    assert exiting.in_flight == 0  # type: ignore[attr-defined]


def test_a_blip_inside_the_grace_never_exits(tmp_path: Path, obi_log: _Records) -> None:
    # Down for 23 checks (115 s) and then healed by the client library itself.
    code, stop = _serve(_listener(tmp_path), "U" + "D" * 23 + "U", stop_after=200)

    assert code == 0 and stop.waits == 200
    assert obi_log.messages() == ["slack connection lost", "slack connection restored"]
    restored = obi_log.records[-1]
    assert restored.levelno == logging.INFO
    assert restored.down_s == 115.0  # type: ignore[attr-defined]


def test_repeated_flaps_restart_the_grace_clock(tmp_path: Path, obi_log: _Records) -> None:
    # Five outages of 100 s each: 500 s down in total, never 120 s in a row.
    states = ("D" * 20 + "U") * 5
    code, _ = _serve(_listener(tmp_path), "U" + states, stop_after=300)

    assert code == 0
    assert obi_log.messages() == ["slack connection lost", "slack connection restored"] * 5


def test_deliberate_stop_returns_success(tmp_path: Path, obi_log: _Records) -> None:
    code, _ = _serve(_listener(tmp_path), "U", stop_after=3)
    assert code == 0
    assert obi_log.messages() == []


def test_deliberate_stop_during_an_outage_still_returns_success(tmp_path: Path) -> None:
    code, _ = _serve(_listener(tmp_path), "UD", stop_after=6)
    assert code == 0


def test_a_probe_that_raises_counts_as_down(tmp_path: Path, obi_log: _Records) -> None:
    def probe() -> bool:
        raise RuntimeError("sdk internals changed")

    clock = _Clock()
    stop = _Stop(clock)
    code = _listener(tmp_path)._serve(
        probe=probe, stop=stop, pending=list, poll=POLL, grace=GRACE, drain=0.0, clock=clock
    )
    assert code == EXIT_CONNECTION_LOST
    assert obi_log.messages()[0] == "slack connection lost"


def test_exit_waits_for_in_flight_answers_but_only_so_long(
    tmp_path: Path, obi_log: _Records
) -> None:
    stuck: Future[Any] = Future()  # an answer that never finishes
    started = time.monotonic()
    code, _ = _serve(_listener(tmp_path), "D", pending=lambda: [stuck], drain=0.2)
    elapsed = time.monotonic() - started

    assert code == EXIT_CONNECTION_LOST  # L4: returns even though the answer is still running
    assert 0.2 <= elapsed < 5.0
    assert obi_log.records[-1].in_flight == 1  # type: ignore[attr-defined]


def test_exit_does_not_wait_when_in_flight_answers_are_already_done(tmp_path: Path) -> None:
    done: Future[Any] = Future()
    done.set_result(None)
    started = time.monotonic()
    code, _ = _serve(_listener(tmp_path), "D", pending=lambda: [done], drain=30.0)
    assert code == EXIT_CONNECTION_LOST
    assert time.monotonic() - started < 5.0


def test_beacon_follows_the_real_connection_state(tmp_path: Path) -> None:
    path = tmp_path / "slack.heartbeat.json"
    seen: list[tuple[bool, bool]] = []
    heartbeat = svc.Heartbeat(path, name="slack", interval=3600.0)  # no periodic beat in-test
    listener = _listener(tmp_path, heartbeat)
    states = iter("UDDU")

    def probe() -> bool:
        up = next(states, "U") == "U"
        record = svc.read_heartbeat(path)  # what status would have shown BEFORE this check
        assert record is not None
        seen.append((up, record.connected))
        return up

    clock = _Clock()
    code = listener._serve(
        probe=probe,
        stop=_Stop(clock, stop_after=5),
        pending=list,
        poll=POLL,
        grace=GRACE,
        drain=0.0,
        clock=clock,
    )

    assert code == 0
    # (probe result, beacon before that probe): the beacon trails each change by one check.
    assert seen == [(True, True), (False, True), (False, False), (True, False), (True, True)]
    final = svc.read_heartbeat(path)
    assert final is not None and final.connected is False  # stop() marks it disconnected


def test_beacon_says_not_connected_when_exiting_for_restart(tmp_path: Path) -> None:
    path = tmp_path / "slack.heartbeat.json"
    heartbeat = svc.Heartbeat(path, name="slack", interval=3600.0)
    code, _ = _serve(_listener(tmp_path, heartbeat), "D")
    assert code == EXIT_CONNECTION_LOST
    record = svc.read_heartbeat(path)
    assert record is not None and record.connected is False


# --- run(): how the serve loop's verdict is handed back -----------------------------------------


class _FakeWeb:
    def __init__(self, **_kwargs: object) -> None:
        pass

    def auth_test(self) -> dict[str, str]:
        return {"user_id": "U_BOT"}


class _FakeSocketClient:
    instances: list[_FakeSocketClient] = []

    def __init__(self, **_kwargs: object) -> None:
        self.socket_mode_request_listeners: list[object] = []
        self.connected = False
        self.closed = False
        _FakeSocketClient.instances.append(self)

    def connect(self) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    def close(self) -> None:
        self.closed = True


def _run_with_serve_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: int
) -> tuple[int, _FakeSocketClient]:
    import slack_sdk.socket_mode
    import slack_sdk.web

    _FakeSocketClient.instances.clear()
    monkeypatch.setattr(slack_sdk.socket_mode, "SocketModeClient", _FakeSocketClient)
    monkeypatch.setattr(slack_sdk.web, "WebClient", _FakeWeb)
    monkeypatch.setattr("obi.slack.listener.signal.signal", lambda *_a: None)
    served: list[dict[str, Any]] = []

    def fake_serve(self: SlackListener, **kwargs: Any) -> int:
        served.append(kwargs)
        return result

    monkeypatch.setattr(SlackListener, "_serve", fake_serve)
    code = _listener(tmp_path).run()
    (client,) = _FakeSocketClient.instances
    assert client.connected and len(served) == 1
    # The probe run() hands the loop is the real session check over this client.
    client.current_session = None  # type: ignore[attr-defined]
    assert served[0]["probe"]() is True
    client.connected = False
    assert served[0]["probe"]() is False
    assert served[0]["pending"]() == []
    return code, client


def test_run_returns_success_and_closes_the_client_on_a_deliberate_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, client = _run_with_serve_result(tmp_path, monkeypatch, 0)
    assert code == 0 and client.closed is True


def test_run_returns_the_restart_code_without_joining_sdk_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # close() joins the SDK's threads with no timeout; a wedged one must not block the exit.
    code, client = _run_with_serve_result(tmp_path, monkeypatch, EXIT_CONNECTION_LOST)
    assert code == EXIT_CONNECTION_LOST and client.closed is False


def test_hard_exit_ends_a_process_that_a_stuck_answer_would_keep_alive() -> None:
    # The reason hard_exit exists (research D4), shown on a real process: a worker that never
    # returns blocks a normal interpreter exit, and must not block the restart.
    import subprocess
    import sys

    program = (
        "import threading\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "from obi.slack.liveness import EXIT_CONNECTION_LOST, hard_exit\n"
        "ThreadPoolExecutor(max_workers=1).submit(threading.Event().wait)\n"
        "print('exiting', flush=False)\n"
        "hard_exit(EXIT_CONNECTION_LOST)\n"
    )
    done = subprocess.run(  # noqa: S603 — fixed program, our own interpreter
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=30, check=False
    )
    assert done.returncode == EXIT_CONNECTION_LOST
    assert done.stdout == "exiting\n"  # buffered output is flushed before the exit


def test_signal_stop_wakes_a_waiting_loop_and_stays_set() -> None:
    import threading

    from obi.slack.listener import _SignalStop

    stop = _SignalStop()
    try:
        started = time.monotonic()
        assert stop.wait(0.05) is False  # nothing set: sleeps the timeout
        assert time.monotonic() - started >= 0.04

        threading.Timer(0.05, stop.set).start()
        started = time.monotonic()
        assert stop.wait(30.0) is True  # woken at once, not after 30 s
        assert time.monotonic() - started < 5.0
        assert stop.wait(30.0) is True and stop.is_set()
        for _ in range(100_000):  # a storm of signals never blocks or raises (pipe full)
            stop.set()
    finally:
        stop.close()


def test_sigterm_stops_a_real_serve_loop_with_success(tmp_path: Path) -> None:
    # End to end on the main thread: the handler run() installs, a real signal, the real wait.
    import os
    import signal
    import threading

    from obi.slack.listener import _SignalStop

    stop = _SignalStop()
    previous = signal.signal(signal.SIGTERM, lambda *_a: stop.set())
    try:
        threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
        started = time.monotonic()
        code = _listener(tmp_path)._serve(probe=lambda: True, stop=stop, pending=list, poll=30.0)
        assert code == 0 and time.monotonic() - started < 10.0
    finally:
        signal.signal(signal.SIGTERM, previous)
        stop.close()
