"""Feature 143: `obi store` end to end, and who may delete when [stores] is present."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core import auditstore
from obi.core.audit import AuditRecorder
from obi.core.config import ConfigError, _parse_stores, load_config


def _config(tmp_path: Path, stores: str = "[stores]\n") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        '[discovery]\nseeds = ["192.0.2.1"]\n[routeros]\nusername = "u"\n'
        f'password = "example-pw"\n[audit]\ndb_path = "{tmp_path}/state/audit.db"\n'
        f'[snmp]\ncommunity = "example-ro"\n[snmp.history]\ndb_path = "{tmp_path}/state/m.db"\n'
        f"{stores}"
    )
    path.chmod(0o600)
    return path


def _old_event(db_path: Path) -> None:
    conn = auditstore.connect(db_path)
    auditstore.insert_event(
        conn, ts=datetime.now(UTC) - timedelta(days=200), kind="action", source="t",
        session_id=None, target=None, summary="ancient needle", payload={}, duration_ms=None,
        outcome="ok", error=None, truncated=False, original_bytes=None,
    )  # fmt: skip
    conn.close()


def test_compact_then_search(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    config = _config(tmp_path, f'[stores]\narchive_dir = "{archive}"\n')
    _old_event(tmp_path / "state" / "audit.db")
    _touch(config)
    runner = CliRunner()

    def store(*args: str) -> str:
        result = runner.invoke(app, ["store", *args, "--scope", str(config)])
        assert result.exit_code == 0, result.output
        return result.output

    assert "would archive and remove 1 rows" in store("compact", "--dry-run")
    assert not list(archive.rglob("*.gz"))
    assert "audit: archived 1 rows, removed 1" in store("compact")
    assert "ancient needle" in store("search", "audit", "NEEDLE")
    assert "in 1 files" in store("status")


def _touch(config: Path) -> None:
    """One newer event, so the old one is not the store's newest row."""

    recorder = AuditRecorder(load_config(config).audit)
    recorder.record("action", source="t", session_id=None, summary="now", payload={})


def test_only_storekeep_deletes_when_configured(tmp_path: Path) -> None:
    _old_event(tmp_path / "state" / "audit.db")
    config = load_config(_config(tmp_path))
    assert config.audit.prune is False
    assert config.snmp is not None and config.snmp.history is not None
    assert config.snmp.history.prune is False
    _touch(tmp_path / "config.toml")
    conn = auditstore.connect_readonly(tmp_path / "state" / "audit.db")
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2


def test_without_the_section_nothing_changes(tmp_path: Path) -> None:
    config_path = _config(tmp_path, "")
    config = load_config(config_path)
    assert config.stores is None and config.audit.prune is True
    result = CliRunner().invoke(app, ["store", "compact", "--scope", str(config_path)])
    assert result.exit_code == 2


@pytest.mark.parametrize("bad", [{"metrics_raw_days": 1}, {"audit_days": 0}, {"logs_days": "7"}, 5])
def test_bad_settings_are_refused(bad: object) -> None:
    with pytest.raises(ConfigError, match="stores"):
        _parse_stores(bad)
