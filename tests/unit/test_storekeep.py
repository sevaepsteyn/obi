"""Feature 143: rows leave a store only after a verified archive, and answers survive it."""

from __future__ import annotations

import gzip
import json
import random
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from obi.core import auditstore, logstore, metricstore, storekeep
from obi.core.metricstore import StoredSample
from obi.core.storekeep import ArchiveError, KeepReport

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
NOW_US = int(NOW.timestamp()) * 1_000_000
DAY_US = storekeep.DAY_US


def _no_pause(_seconds: float) -> None:
    return None


def _sample(device: str, metric: str, ifindex: str, ts_us: int, value: int) -> StoredSample:
    counter = metric.startswith("ifHC")
    return StoredSample(
        ts_us=ts_us, ts_iso=datetime.fromtimestamp(ts_us / 1e6, tz=UTC).isoformat(),
        device=device, address="192.0.2.1", profile="p", metric=metric, ifindex=ifindex,
        ifname=f"ether{ifindex}" if ifindex else None,
        kind="counter64" if counter else "gauge", value=value,
    )  # fmt: skip


def _metrics(tmp_path: Path, *, days: int = 20, silent_days: int = 40) -> Path:
    rng = random.Random(143)
    path = tmp_path / "metrics.db"
    conn = metricstore.connect(path)
    rows: list[StoredSample] = []
    for device, newest in (("core/gw 1", NOW_US), ("dark-gw", NOW_US - silent_days * DAY_US)):
        for ifindex in ("2", "10"):
            total = 0
            for i in range(days * 96, -1, -1):  # every 15 minutes
                total = 0 if rng.random() < 0.002 else total + rng.randrange(10**9)  # resets
                if rng.random() > 0.03:  # missed polls
                    ts = newest - i * 900 * 1_000_000 + rng.randrange(10**6)
                    rows.append(_sample(device, "ifHCInOctets", ifindex, ts, total))
        rows += [
            _sample(device, "cpuTemperature", "", newest - i * 900 * 1_000_000, rng.randrange(900))
            for i in range(days * 96, -1, -1)
        ]
    metricstore.insert_samples(conn, rows)
    conn.commit()
    conn.close()
    return path


def _compact(path: Path, archive: Path, *, dry_run: bool = False) -> KeepReport:
    report = KeepReport(dry_run=dry_run)
    storekeep.compact_metrics(path, archive, raw_days=14, report=report, pause=_no_pause)
    return report


def _archived(archive: Path, store: str) -> list[dict[str, Any]]:
    out = []
    for path in sorted((archive / store).rglob("*.gz")):
        with gzip.open(path, "rt") as handle:
            out += [json.loads(line) for line in handle]
    return out


def _count(path: Path, table: str) -> int:
    with sqlite3.connect(path) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_every_removed_reading_is_in_the_archive(tmp_path: Path) -> None:
    path, archive = _metrics(tmp_path), tmp_path / "archive"
    with sqlite3.connect(path) as conn:
        before = set(conn.execute("SELECT id, ts_us, device, metric, value FROM samples"))
    report = _compact(path, archive)
    with sqlite3.connect(path) as conn:
        after = set(conn.execute("SELECT id, ts_us, device, metric, value FROM samples"))
    kept = {
        (r["id"], r["ts_us"], r["device"], r["metric"], r["value"])
        for r in _archived(archive, "metrics")
    }
    assert after < before and before - after == kept
    assert report.archived == report.deleted == {"metrics": len(kept)}
    assert all(f.stat().st_mode & 0o077 == 0 for f in archive.rglob("*.gz"))
    assert _compact(path, archive).archived.get("metrics", 0) == 0  # idempotent


@pytest.mark.parametrize("device", ["core/gw 1", "dark-gw"])
@pytest.mark.parametrize("metric", ["ifHCInOctets", "cpuTemperature"])
def test_answers_agree_before_and_after(tmp_path: Path, device: str, metric: str) -> None:
    path = _metrics(tmp_path)

    def ask() -> list[Any]:
        conn = metricstore.connect_readonly(path)
        try:
            return metricstore.query_summaries(
                conn, device=device, metrics=[metric], since_us=NOW_US // DAY_US * DAY_US
                - 80 * DAY_US, until_us=NOW_US + 1,
            )  # fmt: skip
        finally:
            conn.close()

    def chart() -> list[Any]:
        conn = metricstore.connect_readonly(path)
        since = (NOW_US // DAY_US - 64) * DAY_US
        try:  # 64 day-long buckets, aligned with the rollup hours
            return metricstore.query_series(
                conn, device=device, metric=metric, since_us=since,
                until_us=since + 64 * DAY_US, buckets=64,
            )  # fmt: skip
        finally:
            conn.close()

    summaries, series = ask(), chart()
    _compact(path, tmp_path / "archive")
    for old, new in zip(summaries, ask(), strict=True):
        assert (new.ifname, new.unit, new.samples, new.last_us) == (
            old.ifname, old.unit, old.samples, old.last_us
        )  # fmt: skip
        assert (new.peak, new.low) == pytest.approx((old.peak, old.low))
        assert new.avg == pytest.approx(old.avg)
    for old, new in zip(series, chart(), strict=True):
        assert new.ifname == old.ifname
        for a, b in zip(old.buckets, new.buckets, strict=True):
            assert a.n == b.n
            if a.n:
                assert (b.avg, b.min, b.max) == pytest.approx((a.avg, a.min, a.max))


def test_a_dark_device_keeps_its_own_last_days(tmp_path: Path) -> None:
    path = _metrics(tmp_path)
    _compact(path, tmp_path / "archive")
    conn = metricstore.connect_readonly(path)
    fresh = {f.device: f for f in metricstore.device_freshness(conn, now_us=NOW_US)}
    assert fresh["dark-gw"].newest_us == pytest.approx(NOW_US - 40 * DAY_US, abs=10**6)
    assert fresh["dark-gw"].cadence_us == pytest.approx(900 * 10**6, rel=0.01)
    oldest = metricstore.oldest_us(conn)
    assert oldest is not None and oldest < NOW_US - 59 * DAY_US


def test_failed_check_deletes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _metrics(tmp_path)
    before = _count(path, "samples")
    monkeypatch.setattr(storekeep, "_digest", lambda _path: "corrupt")
    with pytest.raises(ArchiveError):
        _compact(path, tmp_path / "archive")
    assert _count(path, "samples") == before and _count(path, "rollups") == 0
    assert not list((tmp_path / "archive").rglob("*.gz"))


@pytest.mark.parametrize("step", ["roll_up", "delete_compacted"])
def test_interrupted_run_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    (tmp_path / "whole").mkdir()
    (tmp_path / "broken").mkdir()
    whole, broken = _metrics(tmp_path / "whole"), _metrics(tmp_path / "broken")
    _compact(whole, tmp_path / "a")
    real, calls = getattr(metricstore, step), [0]

    def dies(*args: Any, **kwargs: Any) -> Any:
        calls[0] += 1
        if calls[0] == 3:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(metricstore, step, dies)
    with pytest.raises(KeyboardInterrupt):
        _compact(broken, tmp_path / "b")
    _compact(broken, tmp_path / "b")
    for table in ("samples", "rollups"):
        with sqlite3.connect(whole) as a, sqlite3.connect(broken) as b:
            query = f"SELECT * FROM {table} ORDER BY 1, 2, 3, 4"
            assert a.execute(query).fetchall() == b.execute(query).fetchall()
    ids = [r["id"] for r in _archived(tmp_path / "b", "metrics")]
    assert len(ids) == len(set(ids)) == len(_archived(tmp_path / "a", "metrics"))


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    path = _metrics(tmp_path)
    before = _count(path, "samples")
    planned = _compact(path, tmp_path / "archive", dry_run=True)
    assert _count(path, "samples") == before and not (tmp_path / "archive").exists()
    assert _compact(path, tmp_path / "archive").deleted == planned.deleted


def _events(tmp_path: Path) -> Path:
    path = tmp_path / "audit.db"
    conn = auditstore.connect(path)
    for day in (200, 200, 150, 5, 0):
        auditstore.insert_event(
            conn, ts=NOW - timedelta(days=day), kind="action", source="t", session_id=None,
            target=None, summary=f"needle {day}", payload={"day": day}, duration_ms=None,
            outcome="ok", error=None, truncated=False, original_bytes=None,
        )  # fmt: skip
    conn.close()
    return path


def _logs(tmp_path: Path) -> Path:
    path = tmp_path / "logs.db"
    conn = logstore.connect(path)
    for index, day in enumerate((200, 200, 150, 5, 300)):  # the newest ROW is an old event
        ts = NOW - timedelta(days=day)
        conn.execute(
            "INSERT INTO logs (ts_us, ts_iso, host, topics, message, raw_line, collectors, "
            "dedup_key) VALUES (?, ?, 'gw', 'system,info', ?, 'raw', 'c', ?)",
            (int(ts.timestamp()) * 1_000_000, ts.isoformat(), f"needle {day}", str(index)),
        )
        conn.execute(
            "INSERT INTO logs_fts (rowid, message, host, topics) "
            "VALUES (?, ?, 'gw', 'system,info')",
            (index + 1, f"needle {day}"),
        )
    conn.commit()
    conn.close()
    return path


@pytest.mark.parametrize(
    ("store", "build", "table", "left"),
    [("audit", _events, "events", 2), ("logs", _logs, "logs", 2)],
)
def test_old_events_are_archived_searchable_and_unindexed(
    tmp_path: Path, store: str, build: Any, table: str, left: int
) -> None:
    path, archive = build(tmp_path), tmp_path / "archive"

    def run() -> KeepReport:
        report = KeepReport()
        storekeep.archive_events(
            store, path, archive, keep_days=90, now=NOW, report=report, pause=_no_pause
        )
        return report

    assert run().deleted == {store: 3}
    assert _count(path, table) == left
    with sqlite3.connect(path) as conn:
        hits = conn.execute(
            f"SELECT COUNT(*) FROM {table}_fts WHERE {table}_fts MATCH 'needle'"
        ).fetchone()[0]
        assert hits == left
        conn.execute(f"INSERT INTO {table}_fts({table}_fts) VALUES ('integrity-check')")
    found = list(storekeep.search(archive, store, "NEEDLE 200"))
    assert len(found) == 2
    day = date.fromisoformat(found[0]["ts_iso"][:10])
    assert list(storekeep.search(archive, store, "needle", since=day, until=day))
    assert not list(storekeep.search(archive, store, "needle 200", since=day + timedelta(days=1)))
    assert run().deleted == {}


def test_late_rows_join_a_further_part(tmp_path: Path) -> None:
    first = [{"id": 1}, {"id": 2}]
    assert storekeep.archive_rows(tmp_path, "2026-01-01", first) == 2
    assert storekeep.archive_rows(tmp_path, "2026-01-01", first) == 0
    assert storekeep.archive_rows(tmp_path, "2026-01-01", [*first, {"id": 3}]) == 1
    assert storekeep.archive_rows(tmp_path, "2026-01-01", [*first, {"id": 3}, {"id": 4}]) == 1
    assert len(list(tmp_path.glob("*.gz"))) == 3


def _rotate(tmp_path: Path, pause: Any = _no_pause) -> KeepReport:
    report = KeepReport()
    storekeep.rotate_text_logs(
        tmp_path, tmp_path / "archive", min_bytes=100, now=NOW, report=report,
        wait_s=3, pause=pause,
    )  # fmt: skip
    return report


def _archived_text(tmp_path: Path) -> str:
    files = sorted((tmp_path / "archive" / "text-logs").glob("*.gz"))
    return "".join(gzip.decompress(f.read_bytes()).decode() for f in files)


def test_an_open_log_is_left_alone_then_rotated_once_closed(tmp_path: Path) -> None:
    log = tmp_path / "radio.log"
    (tmp_path / "small.log").write_text("x")
    with log.open("a") as writer:
        writer.write("old line\n" * 1000)
        writer.flush()
        report = _rotate(tmp_path)
        assert report.in_use == ["radio.log"] and not report.rotated and not report.failures
        writer.write("last line\n")
    ran_at = log.stat().st_mtime_ns
    assert _rotate(tmp_path).rotated
    # Empty, but as old as the last run: the dash reads the job's age from it.
    assert log.read_text() == "" and log.stat().st_mtime_ns == ran_at
    assert _archived_text(tmp_path) == "old line\n" * 1000 + "last line\n"
    assert (tmp_path / "small.log").read_text() == "x"


def test_a_writer_that_slips_in_before_the_rename_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "dash.log"
    log.write_text("old line\n" * 100)
    real, writers = storekeep.held_open, []

    def slips_in(path: Path) -> bool:
        held = real(path)
        if not writers:
            writers.append(log.open("a"))  # opened after the check, before the rename
        return held

    def finishes(_seconds: float) -> None:
        if not writers[0].closed:
            writers[0].write("late line\n")
            writers[0].close()
            log.write_text("next run\n")

    monkeypatch.setattr(storekeep, "held_open", slips_in)
    report = _rotate(tmp_path, finishes)
    assert len(report.rotated) == 1 and not report.failures
    assert _archived_text(tmp_path) == "old line\n" * 100 + "late line\n"
    assert log.read_text() == "next run\n"


def test_the_empty_log_never_replaces_one_its_writer_started(tmp_path: Path) -> None:
    moved, log = tmp_path / "a.log.rotating-1", tmp_path / "a.log"
    moved.write_text("old")
    log.write_text("new run")
    storekeep._leave_empty(log, moved)
    assert log.read_text() == "new run" and len(list(tmp_path.iterdir())) == 2


def test_a_log_whose_archive_fails_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "dash.log").write_text("line\n" * 100)
    monkeypatch.setattr(storekeep, "_digest", lambda _path: "corrupt")
    assert _rotate(tmp_path).failures
    monkeypatch.undo()
    assert _rotate(tmp_path).rotated  # the renamed file is picked up again
    assert _archived_text(tmp_path) == "line\n" * 100


def test_two_runs_never_overlap(tmp_path: Path) -> None:
    with storekeep.exclusive(tmp_path) as first, storekeep.exclusive(tmp_path) as second:
        assert first and not second


def test_vacuum_shrinks_the_file(tmp_path: Path) -> None:
    path = _metrics(tmp_path, days=40)
    _compact(path, tmp_path / "archive")
    before, after = storekeep.vacuum(path)
    assert after < before * 0.7
