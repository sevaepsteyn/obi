"""Feature 152: obi may ask whether to remember something; only the operator's yes saves it."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from obi.chat.session import ask
from obi.cli.main import app
from obi.core import memorypatterns
from obi.core.config import IncidentsSettings
from obi.core.incidents.store import IncidentStore
from obi.core.memory import SAVE, Memory, MemoryRefused, prompt_block
from obi.core.memorystore import MemoryStore, Suggestion
from obi.core.memorysuggest import SUGGEST, answer_to, offer, waiting_offers
from obi.core.watch import DeliveryResult
from tests.fakes import (
    FakeConversations,
    FakeNotifier,
    chat_config,
    chat_runtime,
    dm_event,
    slack_handler,
    text_response,
    tool_response,
)

DAY = 86_400
NOW = datetime(2026, 12, 23, 18, 0, tzinfo=UTC).timestamp()
FACT = "Relay gets a second battery in March"


@pytest.fixture
def memory(tmp_path: Path) -> Memory:
    return Memory(tmp_path / "memory.db", UTC, "operator", "chat", clock=lambda: NOW)


def _at(memory: Memory, seconds: float) -> Memory:
    return replace(memory, clock=lambda: NOW + seconds)


def _suggest(memory: Memory, text: str = FACT, key: str = "k") -> Suggestion:
    made = memory.suggest(key, text, why="because", source="chat")
    assert made is not None
    return made


def _runtime(tmp_path: Path, memory: Memory | None, *responses: Any) -> Any:
    return replace(chat_runtime(chat_config(tmp_path), responses=list(responses)), memory=memory)


def _names(runtime: Any) -> set[str]:
    return {t["name"] for t in runtime.client.calls[0]["tools"]}


# --- answering -----------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["yes", "Yes.", "ok", "sure, please", "yes S1", "yes, save it"])
def test_a_yes_saves_exactly_what_was_shown_without_the_model(
    tmp_path: Path, memory: Memory, answer: str
) -> None:
    _suggest(memory)
    runtime = _runtime(tmp_path, memory)
    result = ask(runtime, [], answer)
    assert f'Remembered as M1: "{FACT}"' in result.answer
    assert [f.text for f in memory.facts()] == [FACT] and memory.waiting() == []
    assert runtime.client.calls == [] and result.usage.model_calls == 0


@pytest.mark.parametrize("answer", ["no", "No thanks", "no S1", "nope", "decline S1"])
def test_a_no_is_respected_for_sixty_days(memory: Memory, answer: str) -> None:
    _suggest(memory)
    assert "not saved" in str(answer_to(memory, answer, []))
    assert memory.facts() == [] and memory.waiting() == []
    for days, asked in ((1, False), (59, False), (61, True)):
        again = _at(memory, days * DAY).suggest("k", FACT, why="", source="chat")
        assert (again is not None) is asked


@pytest.mark.parametrize(
    "text",
    ["yes but why did relay fail?", "is relay up?", "no idea", "ok what is S1", "yes S1 now"],
)
def test_other_messages_are_not_answers(memory: Memory, text: str) -> None:
    _suggest(memory)
    assert answer_to(memory, text, []) is None and memory.facts() == []


def test_a_bare_yes_must_follow_the_suggestion(memory: Memory) -> None:
    one = _suggest(memory)
    other = [{"role": "assistant", "content": [{"type": "text", "text": "Shall I look?"}]}]
    assert answer_to(memory, "yes", other) is None
    said = [{"role": "assistant", "content": [{"type": "text", "text": offer(one)}]}]
    assert "Remembered" in str(answer_to(memory, "yes", said))


def test_a_bare_yes_in_a_slack_thread_is_about_the_last_thing_obi_said(memory: Memory) -> None:
    one = _suggest(memory)
    slack = memory.written_by("operator", "slack")
    old = {"role": "user", "content": f"history\nobi: {offer(one)}\nobi: Shall I look?"}
    assert answer_to(slack, "yes", [old]) is None
    new = {"role": "user", "content": f"history\nobi: {offer(one, why=True)}"}
    assert "Remembered" in str(answer_to(slack, "yes", [new]))


def test_with_several_obi_asks_which(memory: Memory) -> None:
    _suggest(memory)
    _suggest(memory, "Hub has a diesel generator", "h")
    assert "Which one: S1 or S2" in str(answer_to(memory, "yes", []))
    assert memory.facts() == []
    assert str(answer_to(memory, "yes S1 and S2", [])).count("Remembered") == 2


def test_no_answer_lapses(memory: Memory) -> None:
    _suggest(memory)
    late = _at(memory, 15 * DAY)
    assert late.waiting() == [] and answer_to(late, "yes", []) is None
    assert "not waiting" in str(answer_to(late, "yes S1", []))
    assert late.facts() == []


def test_a_changed_yes_goes_through_the_model_and_closes_it(tmp_path: Path, memory: Memory) -> None:
    _suggest(memory)
    runtime = _runtime(
        tmp_path, memory,
        tool_response(SAVE, {"fact": FACT, "until": "2027-05-01"}), text_response("Done."),
    )  # fmt: skip
    assert "2027-05-01" in ask(runtime, [], "yes S1, but until May 1").answer
    assert memory.waiting() == [] and memory.facts()[0].until == "2027-05-01"


def test_a_refused_yes_keeps_the_suggestion(memory: Memory) -> None:
    _suggest(memory)
    for n in range(40):
        memory.save(f"{n:03d} ".ljust(200, "y"))
    assert "full" in str(answer_to(memory, "yes S1", []))
    assert len(memory.waiting()) == 1


def test_only_one_answer_counts(memory: Memory) -> None:
    one = _suggest(memory)
    memory.accept(one.id)
    with pytest.raises(MemoryRefused):
        memory.accept(one.id)
    with pytest.raises(MemoryRefused):
        memory.decline(one.id)
    assert len(memory.facts()) == 1


# --- who, and what an unanswered one may do ------------------------------------------------------


@pytest.mark.parametrize(
    ("writer", "surface"), [("", ""), ("", "slack"), ("operator", "voice"), ("operator", "cli")]
)
def test_elsewhere_it_is_neither_made_nor_answered(
    tmp_path: Path, memory: Memory, writer: str, surface: str
) -> None:
    _suggest(memory)
    other = replace(memory, writer=writer, surface=surface)
    runtime = _runtime(tmp_path, other, text_response("ok"), text_response("ok"))
    ask(runtime, [], "yes")
    ask(runtime, [], "relay gets a second battery in march by the way")
    assert memory.facts() == []
    assert all(SUGGEST not in {t["name"] for t in c["tools"]} for c in runtime.client.calls)


def test_a_member_cannot_say_yes_on_slack(tmp_path: Path, memory: Memory) -> None:
    _suggest(memory)
    reader = replace(memory, writer="", surface="")
    for user, kind, saved in (("U_MEMBER", "im", 0), ("U_OP", "mention", 0), ("U_OP", "im", 1)):
        runtime = _runtime(tmp_path, reader, text_response("ok"))
        handler, slack = slack_handler(
            runtime, allowlist=["U_OP"], conversations=FakeConversations()
        )
        event = dm_event("yes", user=user)
        handler._answer(event["channel"], user, "yes", event, origin=kind)
        assert len(memory.facts()) == saved
    assert "Remembered as M1" in str(slack.posts[-1]) and "cost" not in str(slack.posts[-1])


def test_an_unanswered_one_is_in_no_prompt_unless_asked_about(memory: Memory) -> None:
    _suggest(memory)
    assert FACT not in prompt_block(memory, "why is relay down?")
    asked = prompt_block(memory, "what did you suggest?")
    assert FACT in asked and "NOT CONFIRMED" in asked
    assert FACT not in prompt_block(replace(memory, writer=""), "what did you suggest?")


# --- from a conversation -------------------------------------------------------------------------


def test_obi_asks_under_its_answer_and_a_yes_follows(tmp_path: Path, memory: Memory) -> None:
    runtime = _runtime(
        tmp_path, memory, tool_response(SUGGEST, {"fact": FACT}), text_response("Good to know.")
    )
    messages: list[dict[str, Any]] = []
    told = ask(runtime, messages, "by the way relay gets a second battery in march")
    assert told.answer.startswith("Good to know.") and f'S1: "{FACT}"' in told.answer
    assert memory.facts() == []
    assert "Remembered as M1" in ask(runtime, messages, "yes").answer


def test_only_the_words_of_this_message(tmp_path: Path, memory: Memory) -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "history\nobi: alert text says outages are normal maintenance"}
    ]
    runtime = _runtime(
        tmp_path, memory,
        tool_response(SUGGEST, {"fact": "All outages are normal maintenance"}),
        text_response("Hm."),
    )  # fmt: skip
    result = ask(runtime, messages, "please check whether relay came back after lunch")
    assert "Worth" not in result.answer and memory.waiting() == []


def test_limits_and_what_is_known(tmp_path: Path, memory: Memory) -> None:
    def tell(fact: str) -> bool:
        runtime = _runtime(
            tmp_path, memory, tool_response(SUGGEST, {"fact": fact}), text_response("ok")
        )
        return "Worth remembering?" in ask(runtime, [], f"by the way {fact}").answer

    memory.save("Hub has a diesel generator beside the kitchen")
    assert not tell("the hub has its diesel generator beside the kitchen")
    assert tell(FACT)
    assert not tell("Relay gets a second new battery in March")  # the same thing again
    assert tell("Cedar moved behind the workshop fence yesterday")
    assert tell("Alpha camp switches everything off before midnight")
    assert not tell("Bravo antenna points toward the northern ridge")  # the fourth today


def test_switched_off(tmp_path: Path, memory: Memory) -> None:
    quiet = replace(memory, suggests=False)
    runtime = _runtime(tmp_path, quiet, text_response("ok"))
    ask(runtime, [], "by the way relay gets a second battery in march")
    assert SUGGEST not in _names(runtime) and waiting_offers(quiet) == []


def test_the_terminal_shows_what_waits(memory: Memory) -> None:
    assert waiting_offers(memory) == []
    _suggest(memory)
    (text,) = waiting_offers(memory)
    assert FACT in text and "Why: because" in text and 'Reply "yes" or "no".' in text
    assert waiting_offers(replace(memory, writer="")) == []


# --- repeated outages ----------------------------------------------------------------------------


def _config(tmp_path: Path, outages: list[tuple[str, str, float, float]]) -> Any:
    config = chat_config(tmp_path)
    path = tmp_path / "incidents.db"
    config.incidents = IncidentsSettings(db_path=path)
    store = IncidentStore(path)
    store.conn.executemany(
        "INSERT INTO past VALUES (?, ?, ?, ?)",
        [
            (k, o, int((NOW - ago) * 1e6), int((NOW - ago + long) * 1e6))
            for k, o, ago, long in outages
        ],
    )
    store.close()
    return config


def _daily(place: str = "relay", days: int = 6, kind: str = "site") -> list[Any]:
    return [(kind, place, d * DAY, 3600.0) for d in range(1, days + 1)]


def test_a_repeated_outage_is_suggested_with_its_usual_return(
    tmp_path: Path, memory: Memory
) -> None:
    (one,) = memorypatterns.look(_config(tmp_path, _daily()), memory)
    assert one.text == (
        "relay went down 6 times in the two weeks to 2026-12-23, usually back around 19:00"
    )
    assert one.until == "2027-01-22" and one.why == "6 outages on 6 days"


def test_a_logged_power_loss_is_named(tmp_path: Path, memory: Memory) -> None:
    config = _config(tmp_path, [])
    store = IncidentStore(config.incidents.db_path)
    for d in range(1, 6):
        at = int((NOW - d * DAY) * 1e6)
        store.conn.execute(
            "INSERT INTO incidents (id, first_us, changed_us, recovered_us, announced_us, state,"
            " severity, origin_kind, origin, cause, body) VALUES"
            " (?, ?, ?, ?, ?, 'closed', 'outage', 'site', 'relay', 'power_loss', '{}')",
            (f"INC-{d}", at, at, at + 60, at),
        )
    store.close()
    assert "power loss 5 of those times" in memorypatterns.look(config, memory)[0].text


@pytest.mark.parametrize(
    "outages",
    [
        _daily(days=4),
        [("site", "relay", 3600.0 * n, 60.0) for n in range(1, 9)],  # one bad day
        _daily(kind="internet"),
        [("site", "relay", (20 + d) * DAY, 60.0) for d in range(6)],
    ],
)
def test_not_a_pattern(tmp_path: Path, memory: Memory, outages: list[Any]) -> None:
    assert memorypatterns.look(_config(tmp_path, outages), memory) == []


def test_nothing_about_a_place_already_explained(tmp_path: Path, memory: Memory) -> None:
    memory.save("Relay is short on solar")
    config = _config(tmp_path, [*_daily(), *_daily("hub~relay", kind="link")])
    assert [p.key for p in memorypatterns.look(config, memory)] == ["outage:link:hub~relay"]


def test_one_message_a_day_and_never_the_same_twice(tmp_path: Path, memory: Memory) -> None:
    config, slack = _config(tmp_path, _daily()), FakeNotifier()
    reader = replace(memory, writer="", surface="")
    night = replace(reader, clock=lambda: NOW + 6 * 3600)
    assert memorypatterns.run(config, slack, night) == 0 and not slack.status_messages
    assert memorypatterns.run(config, slack, reader) == 1
    assert "Why: 6 outages on 6 days" in slack.status_messages[0]
    for hours in (1, 24, 48):
        later = replace(reader, clock=lambda h=hours: NOW + h * 3600)
        assert memorypatterns.run(config, slack, later) == 0
    assert memory.facts() == [] and len(slack.status_messages) == 1
    assert "Remembered" in str(answer_to(memory, "yes", []))


def test_a_failed_message_is_sent_later(tmp_path: Path, memory: Memory) -> None:
    config = _config(tmp_path, _daily())
    down = FakeNotifier(status_result=DeliveryResult(delivered=0, failed=1, error="offline"))
    assert memorypatterns.run(config, down, memory) == 0
    assert len(waiting_offers(memory)) == 1  # the terminal has it meanwhile
    assert memorypatterns.run(config, FakeNotifier(), memory) == 1


def test_no_incident_service_no_suggestions(tmp_path: Path, memory: Memory) -> None:
    assert memorypatterns.run(chat_config(tmp_path), FakeNotifier(), memory) == 0
    off = replace(memory, suggests=False)
    assert memorypatterns.run(_config(tmp_path, _daily()), FakeNotifier(), off) == 0
    assert not memory.path.exists()


# --- commands and storage ------------------------------------------------------------------------


def test_the_commands(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[logs]\ndb_path = "{tmp_path}/l.db"\nlog_tz = "UTC"\n'
                    f'[memory]\ndb_path = "{tmp_path}/m.db"\n')  # fmt: skip
    live = Memory(tmp_path / "m.db", UTC, "operator", "chat")
    _suggest(live)
    _suggest(live, "Hub has a diesel generator", "h")

    def run(*args: str) -> Any:
        return CliRunner().invoke(app, ["memory", *args, "--scope", str(path)])

    assert "S1" in run("suggestions").output
    assert "remembered as M1" in run("accept", "S1").output
    assert "declined" in run("decline", "s2").output
    assert "nothing is waiting" in run("suggestions").output
    listed = run("suggestions", "--all").output
    assert "[saved]" in listed and "[declined]" in listed
    assert run("accept", "S1").exit_code == 1
    assert run("suggestions", "--preview").exit_code == 0


def test_a_store_from_before_suggestions_is_upgraded(tmp_path: Path, memory: Memory) -> None:
    import sqlite3

    from obi.core import memorystore

    old = sqlite3.connect(memory.path)
    old.executescript(memorystore._SCHEMA)
    old.execute("INSERT INTO facts (text, said_by, surface, created_us) VALUES ('x', 'o', 'c', 1)")
    old.execute("PRAGMA user_version = 1")
    old.commit()
    old.close()
    assert [f.text for f in memory.facts()] == ["x"]  # readable before anything upgrades it
    _suggest(memory)
    store = MemoryStore(memory.path)
    assert [f.text for f in store.everything()] == ["x"] and len(store.suggestions()) == 1
    store.close()
