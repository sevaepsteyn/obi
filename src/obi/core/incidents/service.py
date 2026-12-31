"""The incident service (feature 145): feed the rules, store the result, then send (feature 148).

One clock runs through everything. Events move it forward to their own time and timers fire in
between, so a stretch the service missed (the laptop asleep, the tunnel down) is lived through
afterwards in order, by the same code that runs live. While obi cannot see the network the clock
stands still: devices obi cannot reach are not devices that failed.
"""

from __future__ import annotations

import json
import logging
import queue
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

from obi.core import logstore
from obi.core.config import Config, IncidentsSettings
from obi.core.dash import Board, load_board
from obi.core.incidents import render
from obi.core.incidents.engine import MINUTE, SECOND, SETTLING, Effect, Engine
from obi.core.incidents.events import CAUSE, UP, Event, classify
from obi.core.incidents.feed import LiveTail, Row, board_events, parse_live
from obi.core.incidents.history import allowed_by, describe_origin
from obi.core.incidents.map import SiteMap
from obi.core.incidents.push import PushWorker
from obi.core.incidents.replay import REPLAY_LOG_ONLY_US
from obi.core.incidents.sender import Messenger, Sender
from obi.core.incidents.store import IncidentStore, StoreError
from obi.core.maintenance import Maintenance
from obi.core.models import AuditOutcome, AuditRecord, _utcnow

logger = logging.getLogger("obi")

LIVE_MODE, BLIND, WAITING = "live", "blind", "waiting"
#: No turn of the loop, no live line and no new board for this long: obi itself was away.
AWAY_US = 3 * MINUTE
#: After an absence, wait for the log sync (every 5 minutes) to bring what was missed.
CATCH_UP_US = 12 * MINUTE
STORE_EVERY_US = 10 * SECOND
EXPLAIN_EVERY_US = MINUTE
TELL_BLIND_US = 5 * MINUTE


@dataclass
class LogSource:
    """The log store, read by position. Injected so tests need no database."""

    path: Path

    def _with(self, read: Callable[[Any], Any]) -> Any:
        conn = logstore.connect_readonly(self.path)
        try:
            return read(conn)
        finally:
            conn.close()

    def newest(self) -> int:
        return int(self._with(logstore.max_id))

    def after(self, cursor: int) -> tuple[int, list[Row]]:
        def read(conn: Any) -> tuple[int, list[Row]]:
            top = logstore.max_id(conn)
            found = logstore.incident_rows_after(conn, cursor)
            full = len(found) >= 20_000
            return (found[-1][0] if full else max(top, cursor)), [row for _, row in found]

        result: tuple[int, list[Row]] = self._with(read)
        return result

    def synced_since(self, cursor: int, at_us: int) -> bool:
        return bool(self._with(lambda conn: logstore.has_device_line(conn, cursor, at_us)))


@dataclass
class Status:
    mode: str = LIVE_MODE
    blind_since_us: int | None = None
    resumed_us: int = 0
    last_store_us: int = 0
    last_explain_us: int = 0
    last_board_us: int = 0
    names: list[str] = field(default_factory=list)


class IncidentService:
    def __init__(
        self,
        settings: IncidentsSettings,
        store: IncidentStore,
        *,
        home: str,
        tz: tzinfo,
        logs: LogSource,
        board: Callable[[], Board | None],
        lines: queue.Queue[tuple[str, str]],
        maintenance: Callable[[], Maintenance],
        ignore_names: tuple[str, ...] = (),
        extra_sites: tuple[str, ...] = (),
        explain: Callable[[], str] = lambda: "obi cannot reach the network",
        tails: list[LiveTail] | None = None,
        audit: Callable[[AuditRecord], None] | None = None,
        messenger: Messenger | None = None,
        push: PushWorker | None = None,
    ) -> None:
        self.settings, self.store = settings, store
        self.home, self.tz, self.logs = home, tz, logs
        self._board, self._lines, self._maintenance = board, lines, maintenance
        self._ignore, self._extra = ignore_names, extra_sites
        self._explain, self.tails, self._audit = explain, tails or [], audit
        self.push = push
        self.sender = (
            Sender(store, messenger, tz=tz, audit=self._sent) if messenger is not None else None
        )
        self.engine = Engine(SiteMap.build([], home=home))
        self._allowed: Callable[[str, str], bool] = lambda _host, _name: True
        self.status = Status()
        self.clock_us = 0
        self.cursor = 0
        self._last_cycle_us = 0
        self._last_line_us = 0
        self._pruned_us = 0

    # --- starting ----------------------------------------------------------------------------

    def start(self, now_us: int) -> None:
        store = self.store
        self.engine.incidents, self.status = [], Status()
        if self.sender is None:
            store.withdraw("silent")  # the stage went back to silent with messages still waiting
        self.status.names = json.loads(store.get("names") or "[]")
        self._remap([], now_us)
        store.restore(self.engine, now_us)
        self.engine.part_standing(now_us)
        clock, cursor = store.get("clock_us"), store.get("cursor")
        self._last_cycle_us = self._last_line_us = now_us
        if clock is None or cursor is None:
            self.clock_us, self.cursor = now_us, self.logs.newest()
            store.put("started_us", str(now_us))
            return
        self.clock_us, self.cursor = int(clock), int(cursor)
        periods = store.blind_periods(0, now_us)
        if periods and periods[-1][1] is None:
            self.status.blind_since_us = periods[-1][0]
            self._resume(now_us)
        elif now_us - self.clock_us > AWAY_US:
            self._go_blind(self.clock_us, "the incident service was not running")
            self._resume(now_us)

    def _remap(self, boards: list[Board], now_us: int) -> None:
        """Rebuild the map from the newest device list, keeping the last good one."""

        maintenance = self._maintenance()
        flagged: list[str] = []
        for board in boards:
            fleet = [i for t in board.tiles if t.signal == "fleet" for i in t.items]
            # A tile that lost its feed must not shrink the network.
            if len(fleet) * 2 >= len(self.status.names) and fleet:
                self.status.names = [i.label for i in fleet]
            flagged = [i.label for i in fleet if i.maintenance is not None]
        active = Maintenance.build(maintenance.settings, flagged)
        self.engine.sites = SiteMap.build(
            self.status.names,
            home=self.home,
            extra_sites=self._extra,
            extra_links=self.settings.extra_links,
            homes=self.settings.homes,
            excluded=lambda name: active.link(name) is not None,
        )
        self._allowed = allowed_by(active, self._ignore)

    # --- one turn ----------------------------------------------------------------------------

    def cycle(self, now_us: int) -> list[tuple[int, Effect]]:
        """Take in what is new and act on it. Everything it did is stored before it returns."""

        status = self.status
        away = now_us - self._last_cycle_us > AWAY_US
        slept_from, self._last_cycle_us = self._last_cycle_us, now_us
        board = self._board()
        fresh = board is not None and now_us - board.generated_at_us <= AWAY_US
        news = [board] if board and fresh and board.generated_at_us != status.last_board_us else []
        if news:
            status.last_board_us = news[0].generated_at_us
            self._remap(news, now_us)
        if away:
            self._last_line_us = now_us
            if status.mode == LIVE_MODE:
                self._go_blind(slept_from, "obi was asleep")
                self._resume(now_us)
                return []
        reason = self._cannot_see(board if fresh else None, now_us)
        if reason:
            if status.mode != BLIND:
                self._go_blind(now_us, reason)
            if now_us - status.last_explain_us >= EXPLAIN_EVERY_US:
                status.last_explain_us = now_us
                if fresh:
                    self.store.blind_reason(self._explain())
            return []
        if status.mode == BLIND:
            self._resume(now_us)
        if status.mode == WAITING:
            waited = now_us - status.resumed_us
            if waited < CATCH_UP_US and not self.logs.synced_since(self.cursor, status.resumed_us):
                return []
            news = [board] if board and fresh else []  # the present must be judged with the past
            usual = self.engine.rules
            # The dashboard was blind too: its silence then contradicts no log line.
            self.engine.rules = replace(usual, log_only_us=REPLAY_LOG_ONLY_US)
            try:
                return self._take_in(news, now_us)
            finally:
                self.engine.rules = usual
        return self._take_in(news, now_us)

    def _cannot_see(self, board: Board | None, now_us: int) -> str | None:
        """Why obi is blind, or ``None``. A line arriving from a collector is proof of sight."""

        if not self._lines.empty():
            self._last_line_us = now_us
        if now_us - self._last_line_us < MINUTE and self.tails:
            return None
        if board is None:
            quiet = now_us - self._last_line_us > AWAY_US
            return "the dashboard is not running" if quiet else None
        gateways = self.engine.sites.gateways.get(self.home, set())
        states = [
            item.state
            for tile in board.tiles
            if tile.signal == "fleet"
            for item in tile.items
            if item.label.lower() in gateways and item.maintenance is None
        ]
        if states and all(state == "red" for state in states):
            return f"obi cannot reach {self.home}"
        return None

    def _go_blind(self, at_us: int, reason: str) -> None:
        self.status.mode, self.status.last_explain_us = BLIND, 0
        if self.status.blind_since_us is not None:
            return  # still the same absence
        self.status.blind_since_us = at_us
        with self.store.transaction():
            self.store.blind_start(at_us, reason)
        logger.info("incidents blind", extra={"reason": reason})

    def _resume(self, now_us: int) -> None:
        self.status.mode, self.status.resumed_us = WAITING, now_us
        logger.info("incidents catching up", extra={"since_us": self.clock_us})

    def _take_in(self, boards: list[Board], now_us: int) -> list[tuple[int, Effect]]:
        rows: list[Row] = []
        while True:
            try:
                collector, line = self._lines.get_nowait()
            except queue.Empty:
                break
            row = parse_live(line, collector, datetime.fromtimestamp(now_us / 1e6, UTC), self.tz)
            if row is not None:
                rows.append(row)
        cursor = self.cursor
        waiting = self.status.mode == WAITING
        if waiting or now_us - self.status.last_store_us >= STORE_EVERY_US:
            self.status.last_store_us = now_us
            cursor, stored = self.logs.after(self.cursor)
            rows += stored
        events: dict[str, Event] = {}
        for row in rows:
            event = classify(row, self.engine.sites, self._allowed)
            if event is not None and not self.store.is_seen(event.key):
                events[event.key] = event
        effects: list[tuple[int, Effect]] = []
        for event in sorted(events.values(), key=lambda e: (e.at_us, e.kind == UP, e.key)):
            at = min(max(self.clock_us, event.at_us), now_us)
            effects += self._advance(at)
            effects += [(at, e) for e in self.engine.step(event, at)]
        effects += self._advance(now_us)
        for board in boards:
            for event in board_events(board, self.engine.sites):
                if self._allowed("", event.place.item):
                    effects += [(now_us, e) for e in self.engine.step(event, now_us)]
        effects += self._advance(now_us)
        self._write(effects, events, cursor, now_us)
        return effects

    def _advance(self, to_us: int) -> list[tuple[int, Effect]]:
        effects: list[tuple[int, Effect]] = []
        for _ in range(10_000):
            due = self.engine.next_due()
            if due is None or due > to_us:
                break
            at = max(due, self.clock_us)
            effects += [(at, e) for e in self.engine.tick(at)]
        self.clock_us = max(self.clock_us, to_us)
        return effects

    def _write(
        self,
        effects: list[tuple[int, Effect]],
        events: dict[str, Event],
        cursor: int,
        now_us: int,
    ) -> None:
        store, status = self.store, self.status
        with store.transaction():
            store.save(self.engine, effects, self._effect_state())
            store.mark_seen((e.key, now_us) for e in events.values())
            store.put("cursor", str(cursor))
            store.put("clock_us", str(self.clock_us))
            store.put("names", json.dumps(status.names))
            if status.mode == WAITING:
                self._settle_blind(events, status.resumed_us)
            if now_us - self._pruned_us > 60 * MINUTE:
                self._pruned_us = now_us
                store.prune_seen(now_us)
                store.forget(self.engine, now_us)
        self.cursor = cursor
        status.mode, status.blind_since_us = LIVE_MODE, None
        for _, effect in effects:
            if effect.kind in ("post", "reply"):
                self._record(effect)

    # --- messages (feature 148) --------------------------------------------------------------

    def _effect_state(self) -> str:
        if self.sender is None:
            return "silent"
        return "paused" if self.store.paused else "pending"

    def send(self, now_us: int) -> None:
        """Send what is due. Recording never waits for this, and never fails because of it."""

        if self.sender is None or self.store.paused:
            return
        try:
            self._tell_blind(now_us)
            if self.status.mode != WAITING:
                self.sender.turn(now_us)
        except Exception as exc:  # noqa: BLE001 — a fault in telling must not stop recording
            logger.error("incident messages failed", extra={"error": repr(exc)})

    def _tell_blind(self, now_us: int) -> None:
        assert self.sender is not None
        periods = self.store.blind_periods(now_us - 24 * 60 * MINUTE, now_us)
        if not periods:
            return
        start, end, reason = periods[-1]
        if end is None and self.status.mode != BLIND:
            return  # catching up: the logs may still tell why
        known = self.store.thread(f"blind:{start}") is not None
        # Not said when obi itself was away: there was no one to say it, and nothing to warn of.
        ours = reason.startswith("obi ") and not reason.startswith("obi cannot reach")
        if known or (end is None and not ours and now_us - start >= TELL_BLIND_US):
            text = render.blind_notice(start, end, reason, self.tz)
            self.sender.notice(start, text, now_us)

    def _sent(self, action: str, target: str, text: str, error: str | None) -> None:
        if self._audit is not None:
            self._audit(
                AuditRecord(
                    timestamp=_utcnow(),
                    action=action,
                    target=target,
                    reason="incident message to the operator",
                    outcome=AuditOutcome.ERROR if error else AuditOutcome.OK,
                    params={"text": text} if text else {},
                    detail=error,
                )
            )

    def _settle_blind(self, events: dict[str, Event], resumed_us: int) -> None:
        """Back again: a restart logged by a home router tells lost power from lost internet."""

        restarted = any(
            e.kind == CAUSE and e.fault == "power_loss" and e.place.sites[0] == self.home
            for e in events.values()
        )
        if restarted:
            self.store.blind_reason(f"{self.home} lost power")
        self.store.blind_end(resumed_us)

    def _record(self, effect: Effect) -> None:
        incident = next((i for i in self.engine.incidents if i.id == effect.incident), None)
        what = describe_origin(incident) if incident else ""
        logger.info(
            "incident", extra={"incident": effect.incident, "event": effect.reason, "what": what}
        )
        if self._audit is not None:
            self._audit(
                AuditRecord(
                    timestamp=_utcnow(),
                    action="incident",
                    target=effect.incident,
                    reason=effect.reason,
                    outcome=AuditOutcome.OK,
                    params={"stage": self.settings.stage, "what": what},
                )
            )

    # --- reporting ---------------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        states = [i.state for i in self.engine.incidents if i.announced_us is not None]
        return {
            "at_us": int(time.time() * 1e6),
            "mode": self.status.mode,
            "stage": self.settings.stage,
            "paused": self.store.paused,
            "waiting_since": self.store.waiting_since(),
            "open": sum(s in ("open", "recovering", SETTLING) for s in states),
            "sites": len(self.engine.sites.sites),
            "links": len(self.engine.sites.links),
            "tails": {
                t.name: {"connected": t.state.connected, "error": t.state.error,
                         "last_line_s": t.state.last_line_s}
                for t in self.tails
            },
        }  # fmt: skip


# --- wiring --------------------------------------------------------------------------------------


def _online(refs: list[str], timeout: float = 3.0) -> bool:
    for ref in refs:
        try:
            socket.create_connection((ref, 53), timeout=timeout).close()
            return True
        except OSError:
            continue
    return False


def explain_blind(config: Config, home: str, *, online: Callable[[], bool] | None = None) -> str:
    """obi cannot reach home. The cloud controller is the only other witness (plan)."""

    refs = list(config.dash.ping_refs) if config.dash is not None else []
    if not (online or (lambda: _online(refs)))():
        return "obi has no internet"
    unknown = f"obi cannot reach {home}, and cannot tell why"
    if config.uisp is None:
        return unknown
    from obi.core.drivers.uisp import UispController
    from obi.core.models import Reachability, SourceOutcome

    report = UispController(config.uisp).fetch(name_filter=home, timeout=15.0)
    radios = [
        d for d in report.devices if (d.device.identity or "").lower().split("-")[0] == home
    ]  # fmt: skip
    if report.outcome is not SourceOutcome.REACHABLE or not radios:
        return unknown
    seen = sum(d.reachability is Reachability.REACHABLE for d in radios)
    if seen * 2 >= len(radios):
        return f"{home} looks fine to the controller; obi's own path to it (the tunnel) is down"
    return f"{home} is offline: its internet or its power"


def home_site(config: Config) -> str:
    settings = config.incidents
    if settings is not None and settings.home_site:
        return settings.home_site
    router = config.dash.ping_router if config.dash is not None else ""
    return router.split("-")[0].lower()


def incidents_db(config: Config) -> Path:
    from obi.core.config import default_incidents_db_path

    settings = config.incidents
    return (settings.db_path if settings else default_incidents_db_path()).expanduser()


def push_key(config: Config) -> Path:
    return incidents_db(config).with_name("push-key.pem")


def read_status(config: Config) -> dict[str, Any] | None:
    """What the running service last said of itself; ``None`` when there is nothing to read."""

    path = incidents_db(config)
    if not path.exists():
        return None
    try:
        store = IncidentStore(path, readonly=True)
        try:
            raw = store.get("status")
        finally:
            store.close()
        return dict(json.loads(raw)) if raw else None
    except (StoreError, ValueError):
        return None


def build(config: Config, config_path: Path) -> IncidentService:
    from obi.core.audit import AuditTrail
    from obi.core.maintenance import read_settings

    settings, dash = config.incidents, config.dash
    assert settings is not None and dash is not None and config.logs is not None
    lines: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=50_000)
    tails = [
        LiveTail(address, settings.live_log, lines, user=settings.ssh_user)
        for address in settings.live_collectors
    ]
    home = home_site(config)
    trail = AuditTrail(config.audit_path)
    last = {"settings": config.maintenance}
    messenger: Messenger | None = None
    if settings.stage != "silent":
        from obi.slack.incidents import SlackIncidents

        messenger = SlackIncidents.from_config(config)

    def maintenance() -> Maintenance:
        # Re-read, so entering or leaving maintenance needs no restart; keep the last good one.
        found = read_settings(config_path)
        if found is not None:
            last["settings"] = found
        return Maintenance.build(last["settings"])

    return IncidentService(
        settings,
        IncidentStore(incidents_db(config)),
        home=home,
        tz=config.logs.tzinfo(),
        logs=LogSource(config.logs.db_path.expanduser()),
        board=lambda: load_board(dash.state_dir.expanduser()),
        lines=lines,
        maintenance=maintenance,
        ignore_names=tuple(config.uisp.ignore_names) if config.uisp else (),
        extra_sites=tuple(dash.pager.extra_sites),
        explain=lambda: explain_blind(config, home),
        tails=tails,
        audit=trail.record,
        messenger=messenger,
        push=(
            PushWorker(incidents_db(config), push_key(config), settings.push_contact,
                       config.logs.tzinfo())
            if settings.push_contact else None
        ),
    )  # fmt: skip


def run(
    service: IncidentService,
    *,
    stop: Callable[[], bool],
    beat: Callable[[], None] = lambda: None,
    clock: Callable[[], float] = time.time,
    pause: Callable[[float], None] = time.sleep,
    every_s: float = 2.0,
) -> int:
    """The loop. A failed turn is undone by reloading what was stored; many in a row end it."""

    service.start(int(clock() * 1e6))
    for tail in service.tails:
        tail.start()
    if service.push is not None:
        service.push.start()
    failures = 0
    reported = 0.0
    try:
        while not stop():
            try:
                service.cycle(int(clock() * 1e6))
                failures = 0
                beat()
                service.send(int(clock() * 1e6))
                if clock() - reported > 30:
                    reported = clock()
                    service.store.put("status", json.dumps(service.snapshot()))
            except Exception as exc:  # noqa: BLE001 — one bad turn must not end the service
                failures += 1
                logger.error("incident cycle failed", extra={"error": repr(exc)})
                if failures >= 5:
                    return 1  # launchd starts a clean one
                service.start(int(clock() * 1e6))
            pause(every_s)
    finally:
        for tail in service.tails:
            tail.stop()
        if service.push is not None:
            service.push.stop()
    return 0


__all__ = ["IncidentService", "LogSource", "build", "explain_blind", "home_site", "run"]
