"""Run the incident rules over stored events with a virtual clock (feature 145, US5)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from obi.core.incidents.engine import HOUR, Effect, Engine, Rules
from obi.core.incidents.events import Event
from obi.core.incidents.map import SiteMap

#: The stored past has no dashboard history to confirm a failure, so a log's word is kept longer.
REPLAY_LOG_ONLY_US = 14 * HOUR


@dataclass
class Replay:
    engine: Engine
    effects: list[tuple[int, Effect]] = field(default_factory=list)
    openers: int = 0


def replay(events: Iterable[Event], sites: SiteMap, rules: Rules | None = None) -> Replay:
    """Deterministic: the same events, map and rules always give the same result."""

    result = Replay(Engine(sites, rules or replace(Rules(), log_only_us=REPLAY_LOG_ONLY_US)))
    engine = result.engine

    def advance(until_us: int | None) -> None:
        while (due := engine.next_due()) is not None and (until_us is None or due <= until_us):
            result.effects += [(due, e) for e in engine.tick(due)]
            if until_us is None and due > last_us + 24 * HOUR:
                return

    last_us = 0
    for event in sorted(events, key=lambda e: (e.at_us, e.kind != "down", e.key)):
        advance(event.at_us)
        last_us = event.at_us
        result.openers += event.kind == "down"
        result.effects += [(event.at_us, e) for e in engine.step(event, event.at_us)]
    advance(None)
    return result
