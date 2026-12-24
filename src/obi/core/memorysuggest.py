"""Suggestions in a conversation (feature 152): obi asks, the operator answers, code saves."""

from __future__ import annotations

import re
from typing import Any

from obi.core.memory import MAX_FACT, Memory, MemoryRefused, _stems, clean, said_in
from obi.core.memorystore import DAY_US, MemoryStore, StoreError, Suggestion
from obi.core.toolset import LOW_RISK, ToolContext, ToolDefinition

SUGGEST = "memory_suggest"
PER_DAY = 3
_ASK = "Worth remembering?"

_NUMBERS = r"S\d{1,9}(?:(?:\s*,\s*|\s+)(?:and\s+)?S\d{1,9})*"
_ANSWER = re.compile(
    r"\s*(?:(?P<yes>yes|yep|yeah|y|ok|okay|sure|accept)|(?P<no>no|nope|n|decline))\b[\s,.!:]*"
    r"(?:please\s+)?(?:(?:remember|save|keep)\s+)?(?:to\s+)?"
    rf"(?P<which>{_NUMBERS}|it|that|both|all)?[\s,.!]*(?:please|thanks|thank you)?[\s.!]*",
    re.IGNORECASE,
)


def offer(one: Suggestion, *, alone: bool = True, why: bool = False) -> str:
    until = f" (until {one.until})" if one.until else ""
    text = f'{_ASK} {one.name}: "{one.text}"{until}'
    if why:
        text += f"\nWhy: {one.why}"
    how = 'Reply "yes" or "no".' if alone else f'Reply "yes {one.name}" or "no {one.name}".'
    return f"{text}\n{how}"


def waiting_offers(memory: Memory | None) -> list[str]:
    """What to show when the terminal chat opens."""

    if memory is None or not memory.can_answer or not memory.suggests:
        return []
    try:
        waiting = memory.waiting()
    except (StoreError, OSError):
        return []
    return [offer(s, alone=len(waiting) == 1, why=True) for s in waiting]


def _just_offered(messages: list[dict[str, Any]]) -> set[int]:
    """The suggestions in obi's last message, live or recovered from a Slack thread."""

    last = said_in(messages[-1:])
    last = last[last.rfind("\nobi: ") + 1 :]
    return {int(n) for n in re.findall(rf"{re.escape(_ASK)} S(\d+):", last)}


def answer_to(memory: Memory | None, question: str, before: list[dict[str, Any]]) -> str | None:
    """Settle a yes or no to a suggestion; ``None`` when this message is something else."""

    if memory is None or not memory.can_answer:
        return None
    match = _ANSWER.fullmatch(question)
    if match is None:
        return None
    try:
        waiting = {s.id for s in memory.waiting()}
        which = (match["which"] or "").lower()
        numbers = [int(n) for n in re.findall(r"\d+", which)]
        if not numbers:
            # Without a number it must follow the suggestion, or open a conversation: people answer
            # a direct message without opening its thread.
            numbers = sorted(waiting if not before else _just_offered(before) & waiting)
            if not numbers:
                return None
            if len(numbers) > 1 and which not in ("both", "all"):
                names = " or ".join(f"S{n}" for n in numbers)
                return f'Which one: {names}? For example "yes S{numbers[0]}", or "no to all".'
        return "\n".join(_settle(memory, n, yes=match["yes"] is not None) for n in numbers)
    except (StoreError, OSError) as exc:
        return f"Nothing changed: memory is unreadable just now ({exc})."


def _settle(memory: Memory, number: int, *, yes: bool) -> str:
    try:
        if not yes:
            memory.decline(number)
            return f"OK, S{number} is not saved, and I will not ask again for 60 days."
        fact, _ = memory.accept(number)
    except MemoryRefused as exc:
        return f"Nothing changed: {exc}."
    until = f" (until {fact.until})" if fact.until else ""
    return f'Remembered as {fact.name}: "{fact.text}"{until}\nSay "forget {fact.name}" to undo.'


def offer_tool(memory: Memory | None, question: str) -> tuple[list[ToolDefinition], list[str]]:
    """The means to ask about one fact in this message, and what was asked."""

    offered: list[str] = []
    said = _stems(question)
    if memory is None or not memory.can_answer or not memory.suggests or len(said) < 4:
        return [], offered

    def suggest(_ctx: ToolContext, args: dict[str, Any]) -> str:
        text = clean(str(args.get("fact", "")))
        words = _stems(text)
        if offered:
            return "error: only one suggestion in an answer"
        if not words or len(words & said) < 0.7 * len(words):
            return "error: use the words of the operator's message, nothing you looked up"
        try:
            known = [f.text for f in memory.facts()]
            store = MemoryStore(memory.path)
            try:
                earlier = store.suggestions()
            finally:
                store.close()
            recent = int(memory.clock() * 1e6) - DAY_US
            if sum(s.source != "incidents" and s.created_us > recent for s in earlier) >= PER_DAY:
                return "not suggested: enough for today"
            key = next((s.key for s in earlier if _same(words, s.text)), "said:" + text.lower())
            if any(_same(words, fact) for fact in known):
                return "not suggested: it is already in your notes"
            until = str(args.get("until") or "") or None
            one = memory.suggest(key, text, why="you said it", source=memory.surface, until=until)
        except (MemoryRefused, StoreError, OSError) as exc:
            return f"error: not suggested — {exc}"
        if one is None:
            return "not suggested: it was asked before"
        offered.append(offer(one))
        return "the operator is asked about it under your answer; do not mention it yourself"

    return [
        ToolDefinition(
            name=SUGGEST,
            description=(
                "Ask the operator whether to remember ONE fact stated in the message you are "
                "answering. Only for a lasting fact that will help explain the network later "
                "(power, equipment, places, plans, people's roles) and is not in your notes. "
                "Never for a question, a passing state, a guess, or anything you looked up. "
                "Most messages have none. Nothing is saved; still answer the message."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": f"In their words, clear on its own. At most {MAX_FACT}.",
                    },
                    "until": {
                        "type": "string",
                        "description": "Last day it holds, YYYY-MM-DD, only if they gave an end.",
                    },
                },
                "required": ["fact"],
                "additionalProperties": False,
            },
            handler=suggest,
            risk_class=LOW_RISK,
            mutating=True,
        )
    ], offered


def _same(words: set[str], other: str) -> bool:
    theirs = _stems(other)
    return len(words & theirs) >= 0.6 * max(1, min(len(words), len(theirs)))
