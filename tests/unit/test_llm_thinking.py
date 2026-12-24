"""Unit (feature 151): thinking goes back unchanged within a question and never outlives it."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from anthropic.types import Message

from obi.chat.agent import CUT_OFF_NOTICE, REFUSED_NOTICE, run_conversation
from obi.core.llm import (
    AnthropicLLMClient,
    AuditedLLMClient,
    ChatUnavailable,
    LLMResponse,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
    _to_response,
)

THOUGHT = {"type": "thinking", "thinking": "", "signature": "sig-1"}


class Scripted:
    """Replays responses (or raises them) and keeps a copy of the messages each call was sent."""

    def __init__(self, *script: LLMResponse | Exception) -> None:
        self.script = list(script)
        self.sent: list[list[dict[str, Any]]] = []

    def create_message(self, *, messages: list[dict[str, Any]], **_: Any) -> LLMResponse:
        self.sent.append(copy.deepcopy(messages))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _lookup() -> LLMResponse:
    return LLMResponse(
        "tool_use", [ThinkingBlock(THOUGHT), TextBlock("Checking."), ToolUseBlock("t1", "look", {})]
    )


def _run(client: Any, messages: list[dict[str, Any]]) -> Any:
    return run_conversation(
        client=client, system="s", tools=[], messages=messages, model="m", max_tokens=10,
        dispatch={"look": lambda _: "42"},
    )  # fmt: skip


def test_thinking_goes_back_first_and_unchanged_then_leaves_the_history() -> None:
    client = Scripted(_lookup(), LLMResponse("end_turn", [ThinkingBlock(THOUGHT), TextBlock("42")]))
    messages: list[dict[str, Any]] = [{"role": "user", "content": "q"}]
    assert _run(client, messages).answer == "42"
    assert client.sent[1][1]["content"][0] == THOUGHT
    assert [b["type"] for b in client.sent[1][1]["content"]] == ["thinking", "text", "tool_use"]
    assert "sig-1" not in str(messages)
    assert [b["type"] for b in messages[1]["content"]] == ["text", "tool_use"]


def test_a_failed_call_leaves_no_thinking_behind() -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "q"}]
    with pytest.raises(ChatUnavailable):
        _run(Scripted(_lookup(), ChatUnavailable("offline")), messages)
    assert "sig-1" not in str(messages)


@pytest.mark.parametrize(
    ("stop", "notice"), [("max_tokens", CUT_OFF_NOTICE), ("refusal", REFUSED_NOTICE)]
)
def test_a_reply_that_is_only_thinking_says_why(stop: str, notice: str) -> None:
    client = Scripted(LLMResponse(stop, [ThinkingBlock(THOUGHT)]))
    assert _run(client, [{"role": "user", "content": "q"}]).answer == notice


def test_sdk_thinking_blocks_round_trip_exactly() -> None:
    redacted = {"type": "redacted_thinking", "data": "xyz"}
    message = Message.model_validate(
        {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "m",
            "content": [THOUGHT, redacted, {"type": "text", "text": "hi"}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )  # fmt: skip
    response = _to_response(message)
    assert response.content[:2] == [ThinkingBlock(THOUGHT), ThinkingBlock(redacted)]
    assert response.text() == "hi"


def test_the_request_leaves_thinking_and_effort_to_the_model() -> None:
    seen: dict[str, Any] = {}

    class Messages:
        def create(self, **kwargs: Any) -> Any:
            seen.update(kwargs)
            return None

    client = AnthropicLLMClient("k")
    client._client = type("Fake", (), {"messages": Messages()})()
    client.create_message(system="s", tools=[], messages=[], model="m", max_tokens=1)
    assert not {"thinking", "output_config", "temperature", "tool_choice"} & seen.keys()


def test_the_audit_trail_holds_no_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "obi.core.audit.record_event", lambda kind, **kw: events.append(kw["payload"])
    )
    _run(AuditedLLMClient(Scripted(_lookup(), LLMResponse("end_turn", [TextBlock("ok")]))),
         [{"role": "user", "content": "q"}])  # fmt: skip
    assert len(events) == 2 and "sig-1" not in str(events)
    assert events[1]["messages"][1]["content"][0]["type"] == "text"
