"""Feature 142 (US2): the index-seek freshness query gives the pre-142 verdicts."""

from __future__ import annotations

import random
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from obi.core import metricstore
from obi.core.metricstore import StoredSample

NOW_US = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp()) * 1_000_000
MIN_US = 60 * 1_000_000


def _legacy(conn: sqlite3.Connection) -> dict[str, tuple[int, int | None]]:
    """The query this feature replaced, verbatim in effect: (newest, cadence) per device."""

    out: dict[str, tuple[int, int | None]] = {}
    for device, newest in conn.execute(
        "SELECT device, MAX(ts_us) FROM samples WHERE metric NOT LIKE 'linux:%' GROUP BY device"
    ).fetchall():
        rep = conn.execute(
            "SELECT metric, ifindex FROM samples WHERE device = ? "
            "GROUP BY metric, ifindex ORDER BY COUNT(*) DESC, metric, ifindex LIMIT 1",
            (device,),
        ).fetchone()
        ts = [
            row[0]
            for row in conn.execute(
                "SELECT ts_us FROM samples WHERE device = ? AND metric = ? AND ifindex = ? "
                "ORDER BY ts_us DESC LIMIT 32",
                (device, *rep),
            )
        ]
        out[device] = (newest, metricstore._median_gap_us(ts))
    return out


def _stale(newest: int, cadence: int | None) -> bool | None:
    return None if cadence is None else (NOW_US - newest) > 2 * cadence


def _series(device: str, metric: str, ifindex: str, times: list[int]) -> list[StoredSample]:
    return [
        StoredSample(
            ts_us=ts, ts_iso=datetime.fromtimestamp(ts / 1e6, tz=UTC).isoformat(), device=device,
            address="192.0.2.1", profile="p", metric=metric, ifindex=ifindex, ifname=None,
            kind="gauge", value=1,
        )
        for ts in times
    ]  # fmt: skip


def test_verdicts_match_the_replaced_query(tmp_path: Path) -> None:
    rng = random.Random(142)
    rows: list[StoredSample] = []

    def device(name: str, *, last_min: int, days: float, every: int = 5) -> None:
        end = NOW_US - last_min * MIN_US
        for metric, ifindex, lag in (
            ("cpuLoad", "", 0), ("ifInErrors", "1", 3), ("ifInErrors", "2", 3),
            ("health:board-temperature1", "7101", 9),
        ):  # fmt: skip
            steps = range(max(1, int(days * 1440 / every)))
            rows.extend(
                _series(
                    device=name, metric=metric, ifindex=ifindex,
                    times=[
                        end - i * every * MIN_US - lag * 1_000_000 - rng.randrange(900_000)
                        for i in steps
                        if i == 0 or rng.random() > 0.05
                    ],
                )
            )  # fmt: skip

    device("current", last_min=2, days=3)
    device("missed-one", last_min=8, days=3)
    device("stale", last_min=25, days=3)
    device("silent-for-months", last_min=60 * 24 * 60, days=3)
    device("just-added", last_min=1, days=0.001)
    device("hourly", last_min=50, days=5, every=60)
    device("every-two-days", last_min=60, days=40, every=2880)
    rows += _series("collector-vm", "linux:load", "", [NOW_US - i * 5 * MIN_US for i in range(50)])

    conn = metricstore.connect(tmp_path / "m.db")
    metricstore.insert_samples(conn, rows)
    conn.commit()
    legacy = _legacy(conn)
    fresh = {
        f.device: (f.newest_us, f.cadence_us)
        for f in metricstore.device_freshness(
            conn, now_us=NOW_US, exclude_metric_prefixes=("linux:",)
        )
    }
    assert set(fresh) == set(legacy) and "collector-vm" not in fresh
    for name, (newest, cadence) in legacy.items():
        assert fresh[name][0] == newest, name
        assert _stale(*fresh[name]) == _stale(newest, cadence), name
    assert _stale(*fresh["stale"]) and _stale(*fresh["silent-for-months"])
    assert _stale(*fresh["current"]) is False and _stale(*fresh["just-added"]) is None


def test_no_query_scans_the_whole_table(tmp_path: Path) -> None:
    """The regression that matters: a full scan is invisible in a small test store."""

    conn = metricstore.connect(tmp_path / "m.db")
    metricstore.insert_samples(
        conn, _series("a", "cpuLoad", "", [NOW_US - i * 5 * MIN_US for i in range(9)])
    )
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    metricstore.device_freshness(conn, now_us=NOW_US)
    conn.set_trace_callback(None)
    assert seen
    for sql in seen:
        plan = " | ".join(str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}"))
        assert "SCAN samples" not in plan, plan
