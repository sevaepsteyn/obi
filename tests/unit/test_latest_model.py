"""Unit (feature 153): obi moves to the newest Sonnet by itself, but only to one that works."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from obi.chat.session import ask
from obi.cli.main import app
from obi.core import latest_model as lm
from obi.core.config import load_config
from obi.core.llm import ChatUnavailable, LLMResponse
from obi.core.watch import DeliveryResult, WatchRun
from tests.fakes import (
    FakeNotifier,
    StubLLMClient,
    chat_config,
    chat_runtime,
    text_response,
    tool_response,
)

NOW = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
NEW = "claude-sonnet-6"
LISTED = [
    "claude-opus-9", NEW, "claude-sonnet-6-preview", lm.DEFAULT_MODEL, "claude-sonnet-5",
    "claude-sonnet-4-5-20250929",
]  # fmt: skip


class Lister:
    def __init__(self, models: list[str] | Exception) -> None:
        self.models, self.calls = models, 0

    def list_models(self) -> list[str]:
        self.calls += 1
        if isinstance(self.models, Exception):
            raise self.models
        return self.models


def _follow(
    tmp_path: Path, lister: Lister, notifier: Any = None, *, days: float = 0, problem: Any = None
) -> str:
    return lm.follow_latest(
        chat_config(tmp_path), lister, StubLLMClient([]), notifier,
        now=NOW + timedelta(days=days), trial=lambda _c, _l, m: (problem or {}).get(m),
    )  # fmt: skip


def test_switches_once_and_says_so(tmp_path: Path) -> None:
    lister, notifier = Lister(LISTED), FakeNotifier()
    assert _follow(tmp_path, lister, notifier) == NEW == lm.active_model()
    assert _follow(tmp_path, lister, notifier, days=0.5) == NEW  # not due yet
    assert lister.calls == 1
    assert _follow(tmp_path, lister, notifier, days=1) == NEW
    [message] = notifier.status_messages
    assert NEW in message and f'model = "{lm.DEFAULT_MODEL}"' in message
    assert "costs show as unknown" in message


def test_a_model_that_fails_is_announced_once_and_tried_daily(tmp_path: Path) -> None:
    lister, notifier = Lister(LISTED), FakeNotifier()
    bad = {NEW: "400 thinking"}
    for day in range(3):
        assert _follow(tmp_path, lister, notifier, days=day, problem=bad) == lm.DEFAULT_MODEL
    assert len(notifier.status_messages) == 1 and "400 thinking" in notifier.status_messages[0]
    assert _follow(tmp_path, lister, notifier, days=3) == NEW
    assert len(notifier.status_messages) == 2 and lm.load_state().failed == {}


def test_the_next_newest_is_used_when_the_newest_fails(tmp_path: Path) -> None:
    lister = Lister([NEW, "claude-sonnet-5-10", "claude-sonnet-5-9"])
    assert _follow(tmp_path, lister, problem={NEW: "no"}) == "claude-sonnet-5-10"


def test_an_undelivered_message_is_sent_later(tmp_path: Path) -> None:
    lister = Lister(LISTED)
    down = FakeNotifier(status_result=DeliveryResult(delivered=0, failed=1))
    _follow(tmp_path, lister, down)
    notifier = FakeNotifier()
    _follow(tmp_path, lister, notifier, days=0.1)
    _follow(tmp_path, lister, notifier, days=0.2)
    assert len(notifier.status_messages) == 1


def test_no_list_changes_nothing_and_stays_due(tmp_path: Path) -> None:
    with pytest.raises(ChatUnavailable):
        _follow(tmp_path, Lister(ChatUnavailable("offline")))
    assert _follow(tmp_path, Lister(LISTED), days=0.05) == NEW


@pytest.mark.parametrize(
    "text", ["", "{", "[]", '{"model": "claude-sonnet-4-6"}', '{"model": "junk"}']
)
def test_a_bad_or_older_state_means_the_built_in_model(text: str) -> None:
    lm.state_path().parent.mkdir(parents=True, exist_ok=True)
    lm.state_path().write_text(text)
    assert lm.active_model() == lm.DEFAULT_MODEL


def _use(model: str) -> None:
    lm._save(lm.ModelState(model=model))


def test_config_follows_unless_it_names_a_model(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    base = '[routeros]\nusername = "u"\npassword = "p"\n[discovery]\nseeds = ["10.0.0.1"]\n'
    path.write_text(base)
    path.chmod(0o600)
    _use(NEW)
    chat = load_config(path).chat
    assert (chat.model, chat.follow_latest) == (NEW, True)
    path.write_text(base + '[chat]\nmodel = "claude-sonnet-5"\n')
    chat = load_config(path).chat
    assert (chat.model, chat.follow_latest) == ("claude-sonnet-5", False)


def test_a_running_surface_changes_model_at_the_next_question(tmp_path: Path) -> None:
    runtime = chat_runtime(chat_config(tmp_path), responses=[text_response("ok")])
    runtime.follow_latest = True
    messages: list[dict[str, Any]] = []
    assert ask(runtime, messages, "a").model == lm.DEFAULT_MODEL
    _use(NEW)
    assert ask(runtime, messages, "b").model == NEW
    assert [c["model"] for c in runtime.client.calls] == [lm.DEFAULT_MODEL, NEW]  # type: ignore[attr-defined]


FINDING = {"device": "core-2", "severity": "critical", "summary": "x"}
GOOD = [
    tool_response("dash_status", {}), text_response("core-2 is down"),
    text_response("core-2, since 02:10"),
    tool_response("report_findings", {"findings": [FINDING]}), text_response("done"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("responses", "problem"),
    [
        (GOOD, None),
        ([text_response("core-2")], "without looking"),
        ([GOOD[0], text_response("all fine")], "wrong answer"),
        ([*GOOD[:3], text_response("quiet")], "never filed"),
        ([*GOOD[:3], tool_response("report_findings", {"findings": []}), GOOD[4]], "missed"),
    ],
    ids=["good", "no-lookup", "wrong", "no-report", "missed"],
)
def test_the_trial(tmp_path: Path, responses: list[LLMResponse], problem: str | None) -> None:
    result = lm.run_trial(chat_config(tmp_path), StubLLMClient(responses), NEW)
    assert result is None if problem is None else problem in (result or "")


def test_the_trial_reports_an_api_error(tmp_path: Path) -> None:
    class Refuses:
        def create_message(self, **_: Any) -> LLMResponse:
            raise ChatUnavailable("400: thinking is not supported")

    assert "400" in (lm.run_trial(chat_config(tmp_path), Refuses(), NEW) or "")


@pytest.mark.parametrize(
    ("chat", "args", "checks", "used"),
    [
        ("", [], 1, NEW),
        ("", ["--dry-run"], 0, lm.DEFAULT_MODEL),
        ('model = "claude-sonnet-5"', [], 0, "claude-sonnet-5"),
    ],
    ids=["follows", "dry-run", "configured"],
)
@pytest.mark.parametrize("breaks", [False, True])
def test_watch_run_checks_first_and_always_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    chat: str, args: list[str], checks: int, used: str, breaks: bool,
) -> None:  # fmt: skip
    path = tmp_path / "config.toml"
    path.write_text(f'[logs]\n[watch]\nenabled = true\n[chat]\napi_key = "k"\n{chat}\n')
    path.chmod(0o600)
    calls: list[str] = []
    ran: list[str] = []

    def check(*_a: Any, **_k: Any) -> str:
        calls.append("check")
        if breaks:
            raise ChatUnavailable("offline")
        return NEW

    def cycle(config: Any, *_a: Any, **_k: Any) -> WatchRun:
        ran.append(config.chat.model)
        return WatchRun(started_at=NOW, finished_at=NOW, new_event_count=0, outcome="no_op")

    monkeypatch.setattr(lm, "follow_latest", check)
    monkeypatch.setattr("obi.core.watch.run_cycle", cycle)
    result = CliRunner().invoke(app, ["watch", "run", "--scope", str(path), *args])
    assert result.exit_code == 0, result.output
    assert len(calls) == checks
    assert ran == [lm.DEFAULT_MODEL if breaks and checks else used]
