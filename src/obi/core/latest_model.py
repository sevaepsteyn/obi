"""Following the newest Sonnet (feature 153).

The API pins every model id and offers no "latest" name, so once a day the watcher lists the models.
A newer Sonnet first has to answer obi's own kinds of request, with made-up tool results so no
device is touched. If it does, every surface uses it from the next question on. A ``model`` set in
the config is never replaced.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - typing only; config imports this module
    from obi.core.config import Config
    from obi.core.llm import LLMClient
    from obi.core.watch import Notifier

#: The Sonnet this version of obi was built and tested with; never replaced by an older one.
DEFAULT_MODEL = "claude-sonnet-5-6"
CHECK_EVERY = timedelta(hours=23)  # the watcher runs hourly, so this is once a day

_SONNET = re.compile(r"claude-sonnet-(\d{1,2})(?:-(\d{1,2}))?")


class ModelLister(Protocol):
    def list_models(self) -> list[str]: ...


@dataclass
class ModelState:
    model: str = DEFAULT_MODEL
    checked_at: str | None = None
    #: Newer models that failed the trial, with the reason. Each is announced once, tried daily.
    failed: dict[str, str] = field(default_factory=dict)
    #: Messages not delivered yet; they stay until a delivery succeeds.
    notices: list[str] = field(default_factory=list)


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(Path.home(), ".local", "state")
    return Path(base) / "obi" / "model.json"


def load_state() -> ModelState:
    """The stored state; a missing or damaged file means the built-in model, never an error."""

    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return ModelState(
            model=str(data["model"]),
            checked_at=data.get("checked_at"),
            failed={str(k): str(v) for k, v in dict(data.get("failed") or {}).items()},
            notices=[str(n) for n in data.get("notices") or []],
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ModelState()


def _save(state: ModelState) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def version(model: str) -> tuple[int, int] | None:
    """``(5, 6)`` for ``claude-sonnet-5-6``; ``None`` for other families, dates and previews."""

    match = _SONNET.fullmatch(model)
    return (int(match[1]), int(match[2] or 0)) if match else None


def active_model() -> str:
    """The Sonnet in use when the config names no model."""

    stored = load_state().model
    return max(DEFAULT_MODEL, stored, key=lambda m: version(m) or (0, 0))


def follow_latest(
    config: Config,
    lister: ModelLister,
    client: LLMClient,
    notifier: Notifier | None,
    *,
    now: datetime,
    trial: Callable[[Config, LLMClient, str], str | None] | None = None,
) -> str:
    """Check for a newer Sonnet when one is due, and deliver what is waiting.

    Returns the model to use. Raises only what ``lister`` raises, before anything is changed; the
    check is then still due on the next run.
    """

    state = load_state()
    current = active_model()
    if not state.checked_at or now - datetime.fromisoformat(state.checked_at) >= CHECK_EVERY:
        known = {m: v for m in lister.list_models() if (v := version(m)) is not None}
        newer = [m for m, v in known.items() if v > (version(current) or (0, 0))]
        for model in sorted(newer, key=lambda m: known[m], reverse=True):
            problem = (trial or run_trial)(config, client, model)
            if problem is None:
                state.notices.append(_switched(current, model))
                state.model = current = model
                state.failed.pop(model, None)
                break
            if model not in state.failed:
                state.notices.append(_stayed(current, model, problem))
            state.failed[model] = problem
        state.checked_at = now.astimezone(UTC).isoformat()
        _save(state)
    if notifier is not None and state.notices:
        waiting = [n for n in state.notices if notifier.deliver_status(n).delivered == 0]
        if waiting != state.notices:
            state.notices = waiting
            _save(state)
    return current


def _switched(old: str, new: str) -> str:
    from obi.core.pricing import MODEL_PRICES

    text = (
        f":arrows_counterclockwise: obi now uses *{new}* instead of {old}. It passed a trial with "
        f"obi's chat and log-analysis requests. Slack and web use it from the next question.\n"
        f'To go back, set `model = "{old}"` under `[chat]` in the config and restart Slack and web.'
    )
    if new not in MODEL_PRICES:
        text += "\nIts price is not in obi yet, so costs show as unknown until it is added."
    return text


def _stayed(current: str, new: str, problem: str) -> str:
    return (
        f":warning: A newer Sonnet is out, *{new}*, but it failed obi's trial, so obi stays on "
        f"{current}.\nReason: {problem}\nobi tries again every day and will tell you when it "
        f"switches."
    )


# --- the trial --------------------------------------------------------------------------------

_CANNED = "core-1: up. core-2: DOWN since 02:10 today. All other devices: up."


def run_trial(config: Config, client: LLMClient, model: str) -> str | None:
    """Have ``model`` do obi's two jobs on made-up data; ``None`` or what went wrong."""

    try:
        return _trial_chat(config, client, model) or _trial_watch(config, client, model)
    except Exception as exc:  # noqa: BLE001 - whatever goes wrong, obi keeps the model it has
        return (str(exc) or type(exc).__name__)[:500]


def _trial_chat(config: Config, client: LLMClient, model: str) -> str | None:
    from obi.chat.agent import run_conversation
    from obi.core.prompt import system_prompt
    from obi.core.toolset import build_chat_tools

    tools = build_chat_tools(config)
    dispatch: dict[str, Any] = {tool.name: lambda _args: _CANNED for tool in tools}
    messages: list[dict[str, Any]] = []
    system = system_prompt(None, config=config)
    # The second question comes with another prompt, as a real one can (memory, page tool).
    for question, prompt in (
        ("Which devices are down right now? Look it up.", system),
        ("Since when? Name the device again.", system + "\n\nAnswer briefly."),
    ):
        messages.append({"role": "user", "content": question})
        result = run_conversation(
            client=client, system=prompt, tools=[t.schema() for t in tools], messages=messages,
            model=model, max_tokens=config.chat.max_tokens, dispatch=dispatch,
        )  # fmt: skip
        if question.startswith("Which") and not result.tools_used:
            return "in chat it answered without looking anything up"
        if "core-2" not in result.answer:
            return f"in chat it gave a wrong answer: {result.answer[:200]!r}"
    return None


def _trial_watch(config: Config, client: LLMClient, model: str) -> str | None:
    from obi.chat.agent import run_conversation
    from obi.core.models import LogEvent
    from obi.core.prompt import watch_system_prompt
    from obi.core.toolset import build_watch_tools
    from obi.core.watch import _REPORT_TOOL_SCHEMA, REPORT_TOOL, _render_window, collapse_window

    at = datetime(2026, 1, 2, 2, 10, tzinfo=UTC)
    lines = [
        ("system,error,critical", "rebooted without proper shutdown, power supply 1 failed"),
        ("interface,warning", "ether1-uplink link down"),
    ]
    window = [
        (i, LogEvent(ts=at, host="core-2", topics=topics, message=text))
        for i, (topics, text) in enumerate(lines, 1)
    ]
    reports: list[Any] = []

    def report(args: dict[str, Any]) -> str:
        reports.append(args.get("findings"))
        return "received"

    tools = build_watch_tools(config)
    run_conversation(
        client=client,
        system=watch_system_prompt(),
        tools=[*(t.schema() for t in tools), _REPORT_TOOL_SCHEMA],
        messages=[{"role": "user", "content": _render_window(collapse_window(window))}],
        model=model,
        max_tokens=config.watch.max_tokens,
        dispatch={**{t.name: lambda _args: _CANNED for t in tools}, REPORT_TOOL: report},
    )
    if not reports:
        return "in log analysis it never filed a report"
    if not (isinstance(reports[0], list) and reports[0]):
        return "in log analysis it missed a rebooted router with a failed power supply"
    return None
