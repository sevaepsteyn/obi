# Local stores: archiving and compaction

obi keeps metrics, audit events and syslog in SQLite files under its state dir. `obi store` keeps them small without losing anything: old data is written to a compressed archive, read back and matched, and only then removed.

```toml
[stores]
metrics_raw_days = 14    # full detail; older readings become hourly averages, lows and peaks
audit_days       = 90
logs_days        = 180   # 0 keeps all syslog in the store
text_log_mb      = 20    # rotate *.log files at this size
# archive_dir    = "~/.local/state/obi/archive"
```

With this section present, nothing else deletes metrics or audit rows; without it, `[snmp.history] retain` and `[audit] retention_days` delete old rows with no archive.

```bash
uv run obi store compact --dry-run        # what would move
uv run obi store compact                  # one run (the cron target); safe to interrupt
uv run obi store status                   # live and archive sizes
uv run obi store search logs "link down" --since 2026-08-25 --until 2026-09-07
uv run obi store vacuum metrics           # shrink the file afterwards; pause collectors first
```

```cron
40 3 * * *  obi store compact >> ~/.local/state/obi/store.log 2>&1
```

- Full detail counts back from each device's own last reading, so a device that went dark keeps its final days.
- Charts and questions read hourly summaries and full detail together. Peaks are kept; single readings from compacted days are only in the archive.
- A text log is rotated only while nothing has it open. A daemon keeps its log open, so that log is reported and left alone; to rotate it, rename it to `radio.log.rotating-1`, restart the daemon, and the next run archives it.
- `[weather] retention_days` and `[traffic] retention_days` (default 120) still delete old rows with no archive. Raise them to keep a season; both stores are small.
- Archives are gzip JSON lines, one file per day, readable only by your account. Back them up with the rest of the state dir.
