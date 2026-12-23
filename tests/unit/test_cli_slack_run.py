"""Feature 139: how `obi slack run` ends, and that it routes the Slack client library's logs.

The listener, the chat runtime and the hard exit are replaced at their source modules (the CLI
imports them at call time), so nothing connects anywhere and the test process is never killed.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core.logging import JsonFormatter
from obi.slack.liveness import EXIT_CONNECTION_LOST, POLL_INTERVAL

runner = CliRunner()


def _write_config(tmp_path: Path) -> Path:
    config = tmp_path / "config.toml"
    config.write_text(
        '[inventory]\npath = "inv.json"\n[logs]\ndb_path = "l.db"\n'
        '[slack]\nbot_token = "xoxb-test"\napp_token = "xapp-test"\nallowlist = ["U_OP"]\n'
    )
    config.chmod(0o600)
    return config


@pytest.fixture
def slack_sdk_logger() -> Iterator[logging.Logger]:
    library = logging.getLogger("slack_sdk")
    saved = (library.level, library.propagate, list(library.handlers))
    library.handlers.clear()
    library.setLevel(logging.NOTSET)
    library.propagate = True
    try:
        yield library
    finally:
        library.handlers[:] = saved[2]
        library.setLevel(saved[0])
        library.propagate = saved[1]


def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listener_code: int
) -> tuple[int, list[int], dict[str, Any]]:
    built: dict[str, Any] = {}

    class FakeListener:
        def __init__(self, config: Any, runtime: Any, heartbeat: Any) -> None:
            built["heartbeat"] = heartbeat

        def run(self) -> int:
            return listener_code

    hard_exits: list[int] = []
    monkeypatch.setattr("obi.slack.listener.SlackListener", FakeListener)
    monkeypatch.setattr("obi.slack.liveness.hard_exit", hard_exits.append)
    monkeypatch.setattr(
        "obi.chat.session.build_runtime", lambda _config: SimpleNamespace(context_warning=None)
    )
    monkeypatch.setattr(
        "obi.core.service.service_state", lambda _spec: SimpleNamespace(loaded=False)
    )
    result = runner.invoke(app, ["slack", "run", "--scope", str(_write_config(tmp_path))])
    return result.exit_code, hard_exits, built


def test_connection_lost_ends_the_process_through_the_hard_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slack_sdk_logger: logging.Logger
) -> None:
    # Contract L7. A normal exit would join answer workers and could hang; see research D4.
    exit_code, hard_exits, _ = _run(tmp_path, monkeypatch, EXIT_CONNECTION_LOST)
    assert hard_exits == [EXIT_CONNECTION_LOST]
    assert exit_code == EXIT_CONNECTION_LOST  # (the fake returns, so the normal path follows)


@pytest.mark.parametrize("code", [0, 3])
def test_every_other_status_takes_the_normal_exit(
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slack_sdk_logger: logging.Logger,
) -> None:
    exit_code, hard_exits, _ = _run(tmp_path, monkeypatch, code)
    assert hard_exits == [] and exit_code == code


def test_slack_run_routes_library_logs_and_gives_the_beacon_a_report_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slack_sdk_logger: logging.Logger
) -> None:
    _, _, built = _run(tmp_path, monkeypatch, 0)

    assert slack_sdk_logger.level == logging.WARNING and slack_sdk_logger.propagate is False
    assert [isinstance(h.formatter, JsonFormatter) for h in slack_sdk_logger.handlers] == [True]
    # The beacon must stop saying "connected" if the listener's check loop stops reporting.
    assert built["heartbeat"]._report_ttl == POLL_INTERVAL * 3
