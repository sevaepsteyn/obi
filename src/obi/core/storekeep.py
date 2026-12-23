"""Archive-then-delete maintenance for obi's local stores (feature 143).

One rule governs everything here: a row leaves a store only after a compressed copy of it has been
written, read back from disk and matched. Every step can be interrupted and re-run.

- **metrics**: full detail for ``metrics_raw_days`` (counted back from each device's own newest
  reading), hourly rollups beyond that. The store modules own the SQL.
- **audit / logs**: whole UTC days past their age move to the archive.
- **text logs**: renamed while nobody has them open, archived, verified, then removed.
"""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from obi.core import auditstore, logstore, metricstore, storebase

DAY_US = 86_400 * 1_000_000
#: Rows per delete transaction. Small enough that a collector waiting on the write lock (sqlite's
#: default 5 s) never times out; the pause between batches lets it in.
METRIC_BATCH = 20_000
EVENT_BATCH = 5_000
BATCH_PAUSE_S = 0.05
#: Marks a text log that has been renamed out of its writer's way and awaits archiving.
_ROTATING = ".rotating-"


class ArchiveError(Exception):
    """An archive could not be written or did not read back as written. Nothing was deleted."""


@dataclass
class KeepReport:
    """What one run did (or, with ``dry_run``, would do)."""

    dry_run: bool = False
    archived: dict[str, int] = field(default_factory=dict)
    deleted: dict[str, int] = field(default_factory=dict)
    rotated: list[str] = field(default_factory=list)
    in_use: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def add(self, store: str, *, archived: int = 0, deleted: int = 0) -> None:
        self.archived[store] = self.archived.get(store, 0) + archived
        self.deleted[store] = self.deleted.get(store, 0) + deleted


# --- the verified archive -----------------------------------------------------------------------


def _line(row: dict[str, Any]) -> bytes:
    return json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


def _write_verified(path: Path, chunks: Iterable[bytes]) -> int:
    """gzip ``chunks`` to ``path`` atomically and prove it reads back; returns the chunk count."""

    _private_dir(path.parent)
    tmp = path.with_name(f"{path.name}.tmp")
    wrote = hashlib.sha256()
    count = 0
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0) as out:
            for chunk in chunks:
                out.write(chunk)
                wrote.update(chunk)
                count += 1
        raw.flush()
        os.fsync(raw.fileno())
    try:
        if _digest(tmp) != wrote.hexdigest():
            raise ArchiveError(f"{path.name} did not read back as written")
    except (OSError, EOFError, ArchiveError) as exc:
        tmp.unlink(missing_ok=True)
        raise ArchiveError(f"archive check failed for {path.name}: {exc}") from exc
    os.replace(tmp, path)
    return count


def _digest(path: Path) -> str:
    """SHA-256 of a gzip file's content (a seam: tests corrupt it)."""

    seen = hashlib.sha256()
    with gzip.open(path, "rb") as handle:
        while block := handle.read(1 << 20):
            seen.update(block)
    return seen.hexdigest()


def archive_rows(directory: Path, stem: str, rows: Iterable[dict[str, Any]]) -> int:
    """Ensure all ``rows`` are in a verified ``<stem>[.N].jsonl.gz``; returns how many were new.

    A run that died after archiving finds its rows already present and writes nothing. Rows that
    turned up since (late syslog) go to a further part, so an archive is never overwritten.
    """

    whole = directory / f"{stem}.jsonl.gz"
    parts = [whole] if whole.exists() else []
    while (part := directory / f"{stem}.{len(parts) + 1}.jsonl.gz").exists():
        parts.append(part)
    known: set[bytes] = set()
    for part in parts:
        try:
            with gzip.open(part, "rb") as handle:
                known.update(hashlib.sha256(line).digest() for line in handle)
        except (OSError, EOFError) as exc:
            raise ArchiveError(f"existing archive {part.name} is unreadable: {exc}") from exc
    fresh = (line for line in map(_line, rows) if hashlib.sha256(line).digest() not in known)
    first = next(fresh, None)
    if first is None:
        return 0

    def chunks() -> Iterator[bytes]:
        yield first
        yield from fresh

    name = f"{stem}.jsonl.gz" if not parts else f"{stem}.{len(parts) + 1}.jsonl.gz"
    if (directory / name).exists():
        raise ArchiveError(f"{name} already exists")
    return _write_verified(directory / name, chunks())


# --- metrics ------------------------------------------------------------------------------------


def _slug(name: str) -> str:
    """A filename-safe device name; a changed one gains a hash so two names never share a file."""

    safe = re.sub(r"[^A-Za-z0-9_-]", "_", name)
    return safe if safe == name else f"{safe}-{hashlib.sha256(name.encode()).hexdigest()[:8]}"


def _day_dir(root: Path, store: str, day: date) -> Path:
    return root / store / f"{day:%Y-%m}"


def _utc_day(ts_us: int) -> date:
    return datetime.fromtimestamp(ts_us / 1_000_000, tz=UTC).date()


def compact_metrics(db_path: Path, archive_dir: Path, *, raw_days: int, report: KeepReport,
                    pause: Callable[[float], None] = time.sleep) -> None:  # fmt: skip
    """Archive, roll up and delete each device's days older than its full-detail window."""

    if not db_path.exists():
        return
    conn = metricstore.connect_readonly(db_path) if report.dry_run else metricstore.connect(db_path)
    try:
        for device in metricstore.devices(conn):
            if not report.dry_run:
                # Rows below the boundary were archived and rolled up by a run that then stopped.
                _drain(
                    lambda d=device: metricstore.delete_compacted(conn, d, limit=METRIC_BATCH),  # type: ignore[misc]
                    "metrics", report, pause,
                )  # fmt: skip
            for start_us in metricstore.compactable_days(conn, device, raw_days=raw_days):
                end_us = start_us + DAY_US
                if report.dry_run:
                    count = metricstore.count_range(conn, device, start_us, end_us)
                    report.add("metrics", archived=count, deleted=count)
                    continue
                day = _utc_day(start_us)
                archived = archive_rows(
                    _day_dir(archive_dir, "metrics", day),
                    f"{day}.{_slug(device)}",
                    metricstore.export_range(conn, device, start_us, end_us),
                )
                report.add("metrics", archived=archived)
                metricstore.roll_up(conn, device, start_us, end_us)
                _drain(
                    lambda d=device: metricstore.delete_compacted(conn, d, limit=METRIC_BATCH),  # type: ignore[misc]
                    "metrics", report, pause,
                )  # fmt: skip
    finally:
        conn.close()


def _drain(
    delete: Callable[[], int], store: str, report: KeepReport, pause: Callable[[float], None]
) -> None:
    while deleted := delete():
        report.add(store, deleted=deleted)
        pause(BATCH_PAUSE_S)


# --- audit events and syslog --------------------------------------------------------------------


def archive_events(store: str, db_path: Path, archive_dir: Path, *, keep_days: int,
                   now: datetime, report: KeepReport,
                   pause: Callable[[float], None] = time.sleep) -> None:  # fmt: skip
    """Archive, then delete, whole UTC days older than ``keep_days`` (audit or syslog store)."""

    if not db_path.exists():
        return
    module = {"audit": auditstore, "logs": logstore}[store]
    cutoff_us = int((now - timedelta(days=keep_days)).timestamp()) * 1_000_000 // DAY_US * DAY_US
    conn = module.connect_readonly(db_path) if report.dry_run else module.connect(db_path)
    try:
        # Rows that arrive mid-run (late syslog) sit above this id: unarchived, so never deleted.
        # The newest row itself always stays, because the watcher's position refers to it.
        below_id = module.max_id(conn)
        cursor_us: int | None = None
        while (ts_us := module.next_ts(conn, cursor_us, cutoff_us, below_id)) is not None:
            start_us = ts_us // DAY_US * DAY_US
            end_us = cursor_us = start_us + DAY_US
            if report.dry_run:
                count = module.count_range(conn, start_us, end_us, below_id)
                report.add(store, archived=count, deleted=count)
                continue
            day = _utc_day(start_us)
            archived = archive_rows(
                _day_dir(archive_dir, store, day),
                f"{day}",
                module.export_range(conn, start_us, end_us, below_id),
            )
            report.add(store, archived=archived)
            _drain(
                lambda a=start_us, b=end_us: module.delete_range(  # type: ignore[misc]
                    conn, a, b, below_id, limit=EVENT_BATCH
                ),
                store, report, pause,
            )  # fmt: skip
    finally:
        conn.close()


# --- text logs ----------------------------------------------------------------------------------


def held_open(path: Path) -> bool:
    """Whether any process has ``path`` open. Unknown counts as open: a log is never risked."""

    lsof = shutil.which("lsof") or "/usr/sbin/lsof"  # cron's PATH lacks /usr/sbin
    try:
        done = subprocess.run(
            [lsof, "-nP", "-t", "--", str(path)], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return not (done.returncode == 1 and not done.stdout.strip() and not done.stderr.strip())


def _leave_empty(path: Path, moved: Path) -> None:
    """Put an empty log at ``path`` with the old one's age, unless its writer already made one.

    The dash's pipeline tile reads a log's mtime as the job's last run, and calls a missing log
    "never run": an hourly job would alarm until its next turn.
    """

    was = moved.stat()
    fresh = path.with_name(f"{path.name}.fresh")
    fresh.touch(mode=0o600)
    fresh.chmod(was.st_mode & 0o777)
    os.utime(fresh, ns=(was.st_atime_ns, was.st_mtime_ns))
    with contextlib.suppress(FileExistsError):
        os.link(fresh, path)  # atomic, and never replaces a log the writer has started
    fresh.unlink()


def rotate_text_logs(
    state_dir: Path, archive_dir: Path, *, min_bytes: int, now: datetime, report: KeepReport,
    wait_s: float = 90.0, pause: Callable[[float], None] = time.sleep,
) -> None:  # fmt: skip
    """Move every ``*.log`` at or over ``min_bytes`` into the archive without losing a line.

    A log is renamed while nobody has it open, so its next writer starts a new file and the renamed
    one can only be finished with, never reopened. It is archived once it is closed, and removed
    once the archive has read back. A cron job's log frees up between runs, within ``wait_s``; a
    daemon's never does, so it is left alone and reported until the daemon restarts.
    """

    folders = (state_dir, state_dir / "watch")
    waiting = [
        path
        for folder in folders
        for path in sorted(folder.glob("*.log"))
        if path.is_file() and not path.is_symlink() and path.stat().st_size >= min_bytes
    ]
    # Renamed by an earlier run (or by hand around a daemon restart) but not archived yet.
    waiting += [path for folder in folders for path in sorted(folder.glob(f"*.log{_ROTATING}*"))]

    def name_of(path: Path) -> str:
        return path.relative_to(state_dir).as_posix().replace("/", "-")

    if report.dry_run:
        report.rotated += [name_of(path) for path in waiting]
        return
    waited = 0.0
    while waiting:
        still: list[Path] = []
        for path in waiting:
            try:
                if held_open(path):
                    still.append(path)
                    continue
                if _ROTATING not in path.name:
                    moved = path.with_name(f"{path.name}{_ROTATING}{now:%Y%m%dT%H%M%S}")
                    if moved.exists():
                        raise ArchiveError(f"{moved.name} already exists")
                    path.rename(moved)
                    _leave_empty(path, moved)
                    path = moved
                    if held_open(path):  # a writer slipped in before the rename: let it finish
                        still.append(path)
                        continue
                target = archive_dir / "text-logs" / f"{name_of(path)}.gz"
                if target.exists():
                    raise ArchiveError(f"{target.name} already exists")
                with path.open("rb") as handle:
                    _write_verified(target, iter(lambda h=handle: h.read(1 << 20), b""))  # type: ignore[misc]
                path.unlink()
            except (OSError, ArchiveError) as exc:
                report.failures.append(f"{name_of(path)}: {exc}")
                continue
            report.rotated.append(name_of(path))
        waiting = still
        if waiting and waited >= wait_s:
            report.in_use += [name_of(path) for path in waiting]
            return
        if waiting:
            pause(1.0)
            waited += 1.0


# --- the run ------------------------------------------------------------------------------------


@contextmanager
def exclusive(archive_dir: Path) -> Iterator[bool]:
    """Yield whether this process holds the maintenance lock (released by the OS on any exit)."""

    _private_dir(archive_dir)
    with (archive_dir / ".storekeep.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def search(archive_dir: Path, store: str, text: str, *, since: date | None = None,
           until: date | None = None) -> Iterator[dict[str, Any]]:  # fmt: skip
    """Archived audit or syslog records containing ``text`` (case-insensitive), oldest day first."""

    needle = text.casefold()
    for path in sorted((archive_dir / store).glob("*/*.jsonl.gz")):
        day = date.fromisoformat(path.name[:10])
        if (since is not None and day < since) or (until is not None and day > until):
            continue
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if needle in line.casefold():
                    yield json.loads(line)


def vacuum(db_path: Path) -> tuple[int, int]:
    """Rewrite one store without its free pages; returns (bytes before, after).

    Holds the write lock throughout, so collectors must be paused. sqlite builds a full copy
    first: without room for it the attempt is refused up front.
    """

    before = db_path.stat().st_size
    if shutil.disk_usage(db_path.parent).free < before * 2:
        raise ArchiveError(f"not enough free disk to rewrite {db_path.name}")
    storebase.vacuum(db_path)
    return before, db_path.stat().st_size
