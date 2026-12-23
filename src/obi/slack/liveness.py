"""Slack connection liveness (feature 139): is the Socket Mode session really up, and for how
long has it not been.

Background: on 2026-11-19 the listener lost its WebSocket, never got it back, and stayed alive
and silent for ~32 hours while the beacon said "connected". The listener now polls
:class:`SessionProbe`, feeds a :class:`ConnectionWatch`, and exits with
:data:`EXIT_CONNECTION_LOST` once an outage outlasts :data:`RECONNECT_GRACE`, so the supervisor
(launchd ``KeepAlive``) starts a fresh process. Everything here is pure or trivially thin, so the
timing is testable without ``slack_sdk``, threads or sleeping.
"""

from __future__ import annotations

import contextlib
import os
import sys
from typing import Any, Literal

POLL_INTERVAL = 5.0  # seconds between connection checks (the SDK also pings every 5 s)
# Longest continuous outage tolerated before exiting. The SDK retries a reconnect every 5 s, so
# this is ~24 failed attempts: far past a blip, and it keeps total recovery under 4 minutes.
RECONNECT_GRACE = 120.0
PONG_STALE_AFTER = 30.0  # an open session with no keepalive reply for this long is not working
DRAIN_TIMEOUT = 60.0  # in-flight answers get this long to finish at a connection-loss exit
# Distinct from 2 (config error) and 3 (chat/Slack unavailable at startup) so the supervisor's
# "last exit code" tells the cases apart.
EXIT_CONNECTION_LOST = 4

Transition = Literal["lost", "restored"]


# A real epoch timestamp is far above this; anything below means the SDK changed the time base
# of its keepalive stamp (e.g. to a monotonic clock) and recency can no longer be compared.
_EPOCH_FLOOR = 1_000_000_000.0
_UNSEEN = object()


class SessionProbe:
    """Answers "is ``client``'s Socket Mode session working right now?".

    Working = the client reports an active session AND that session is exchanging keepalives:
    its latest reply is at most :data:`PONG_STALE_AFTER` old. The SDK pings the moment a
    session connects, so a healthy one has a reply within milliseconds; a session that has had
    NO reply is given :data:`PONG_STALE_AFTER` from when this probe first saw it and is then not
    working. That last case matters: the SDK's own stale check only starts after a first reply,
    so a session that connects and then hears nothing would otherwise look connected forever.

    Stateful only for that first-seen time, keyed on the session object. Any error while asking
    counts as not working — the check must never take the listener down.
    """

    def __init__(self, client: Any) -> None:
        self._client = client
        self._session: Any = _UNSEEN  # a sentinel, so the first session seen is always new
        self._first_seen = 0.0

    def __call__(self, now: float) -> bool:
        """``now`` is wall-clock seconds (``time.time()``), the SDK's keepalive time base."""

        try:
            client = self._client
            if not client.is_connected():
                return False
            session = getattr(client, "current_session", None)
            if session is not self._session:
                self._session = session
                self._first_seen = now
            last = getattr(session, "last_ping_pong_time", None)
            if last is not None:
                last = float(last)
                if last >= _EPOCH_FLOOR:
                    return (now - last) <= PONG_STALE_AFTER
                # Unknown time base: recency cannot be judged. Calling that "stale" would
                # restart a healthy listener every grace period, so defer to the SDK here.
                return True
            return (now - self._first_seen) <= PONG_STALE_AFTER
        except Exception:  # noqa: BLE001 — unknown SDK state is "not connected", never a crash
            return False


class ConnectionWatch:
    """Tracks one connection's up/down history from periodic observations.

    ``now`` values are caller-supplied monotonic seconds. Starts connected: the listener only
    begins watching after a successful initial connect.
    """

    def __init__(self, *, grace: float = RECONNECT_GRACE) -> None:
        self._grace = grace
        self.connected = True
        self._down_since: float | None = None
        self.last_outage_s = 0.0  # length of the outage that most recently ended

    def observe(self, connected: bool, now: float) -> Transition | None:
        """Record one check; return the transition it caused, if any."""

        if connected == self.connected:
            return None
        self.connected = connected
        if not connected:
            self._down_since = now
            return "lost"
        self.last_outage_s = self.down_for(now)
        self._down_since = None
        return "restored"

    def down_for(self, now: float) -> float:
        """Seconds the current outage has lasted; ``0.0`` while connected."""

        if self._down_since is None:
            return 0.0
        return max(0.0, now - self._down_since)

    def expired(self, now: float) -> bool:
        """True once the current outage has outlasted the grace period."""

        return self.down_for(now) > self._grace


def hard_exit(code: int) -> None:
    """End the process now with ``code``, without waiting for worker threads.

    A normal interpreter exit joins the answer pool's (non-daemon) threads, so one answer stuck
    in a model or device call would keep an "exiting" listener alive — and deaf — forever. Used
    only for the connection-lost exit; the audit store commits per event, so nothing durable is
    lost by skipping ``atexit``.
    """

    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):  # a closed stream must not block the exit
            stream.flush()
    os._exit(code)
