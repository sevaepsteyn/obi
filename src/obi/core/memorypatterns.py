"""Repeated outages worth remembering (feature 152). Code counts; the operator decides."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from obi.core.config import Config
from obi.core.incidents.render import Recurrence, escape
from obi.core.incidents.store import IncidentStore
from obi.core.memory import Memory, from_config
from obi.core.memorystore import MemoryStore
from obi.core.memorysuggest import offer

DAYS, MIN_OUTAGES, MIN_DAYS = 14, 5, 4
HOLDS_DAYS = 30
PER_MESSAGE = 3
FROM_HOUR, TO_HOUR = 9, 21


@dataclass(frozen=True)
class Proposal:
    key: str
    text: str
    why: str
    until: str


def look(config: Config, memory: Memory) -> list[Proposal]:
    """What the recorded outages of the last two weeks would have obi suggest. Changes nothing."""

    if config.incidents is None or not config.incidents.db_path.expanduser().exists():
        return []
    now = datetime.fromtimestamp(memory.clock(), memory.tz)
    store = IncidentStore(config.incidents.db_path.expanduser(), readonly=True)
    try:
        rows = store.outages(int((now - timedelta(days=DAYS)).timestamp() * 1e6))
    finally:
        store.close()
    places = defaultdict(list)
    for kind, origin, first, end, cause in rows:
        if kind in ("site", "link") and origin:
            places[kind, origin].append((first, end, cause))
    known = [fact.text.lower() for fact in memory.facts()]
    found = []
    for (kind, origin), outages in places.items():
        days = {datetime.fromtimestamp(first / 1e6, memory.tz).date() for first, _, _ in outages}
        if len(outages) < MIN_OUTAGES or len(days) < MIN_DAYS:
            continue
        names = re.findall(r"\w+", origin.lower())
        if any(all(re.search(rf"\b{re.escape(n)}\b", text) for n in names) for text in known):
            continue
        what = escape(origin.replace("~", " - "))
        what = what if kind == "site" else f"the {what} link"
        text = f"{what} went down {len(outages)} times in the two weeks to {now.date()}"
        usual = Recurrence(tuple(end for _, end, _ in outages)).usual_return(memory.tz)
        if usual:
            text += f", usually back around {usual}"
        lost = sum(cause == "power_loss" for _, _, cause in outages)
        if lost >= 2:
            text += f"; its equipment logged a power loss {lost} of those times"
        why = f"{len(outages)} outages on {len(days)} days"
        until = (now + timedelta(days=HOLDS_DAYS)).date().isoformat()
        found.append((len(outages), Proposal(f"outage:{kind}:{origin}", text, why, until)))
    return [p for _, p in sorted(found, key=lambda pair: -pair[0])]


def run(config: Config, notifier: Any, memory: Memory | None = None) -> int:
    """Keep new suggestions and message the operator about them, at most once a day."""

    memory = memory or from_config(config)
    if memory is None or not memory.suggests:
        return 0
    for one in look(config, memory):
        memory.suggest(one.key, one.text, why=one.why, source="incidents", until=one.until)
    now = datetime.fromtimestamp(memory.clock(), memory.tz)
    if notifier is None or not FROM_HOUR <= now.hour < TO_HOUR or not memory.path.exists():
        return 0
    store = MemoryStore(memory.path)
    try:
        last = store.last_sent_us()
        if last and datetime.fromtimestamp(last / 1e6, memory.tz).date() == now.date():
            return 0
        now_us = int(now.timestamp() * 1e6)
        due = [s for s in store.waiting(now_us) if s.source == "incidents" and not s.sent_us]
        due = due[:PER_MESSAGE]
        if not due:
            return 0
        alone = len(store.waiting(now_us)) == 1
        numbers = [s.id for s in due]
        store.mark_sent(numbers, now_us)  # first: an interrupted run must not repeat it
        result = notifier.deliver_status(
            "\n\n".join(offer(s, alone=alone, why=True) for s in due), label="memory suggestion"
        )
        if result.failed:
            store.mark_sent(numbers, None)
            return 0
        return len(due)
    finally:
        store.close()
