"""T022 (feature 011) → 105 → 163: ``unifi_status`` is offered only where an instance asks for it.

Operator decision 2026-08-26: the wifi can be another team's system, so the live-UniFi read is off
by default on every surface. ``[unifi-network] questions = true`` turns it on for chat and MCP;
the watcher and the radio never get it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from obi.core.audit import AuditTrail
from obi.core.config import Config, ConfigError, Secret, UnifiNetworkSettings, load_config
from obi.core.prompt import build_system_prompt
from obi.core.toolset import (
    ToolContext,
    _unifi_status,
    build_chat_tools,
    build_operator_tools,
    build_radio_tools,
    build_shared_tools,
    build_tools,
    build_watch_tools,
)
from tests.fakes import chat_config


def test_unifi_status_is_not_registered() -> None:
    assert "unifi_status" not in {tool.name for tool in build_tools()}


def test_dormant_handler_returns_no_config_string_when_unconfigured(tmp_path: Path) -> None:
    # No [unifi] section and no source → a guiding string, never an exception (unchanged
    # since 011; exercised directly because no dispatch carries the tool any more).
    config = chat_config(tmp_path, routeros=True)  # mikrotik-only host, no unifi
    ctx = ToolContext(config=config, driver=None, audit=AuditTrail(config.audit_path))
    out = _unifi_status(ctx, {})
    assert "No UniFi Network console is configured" in out


def _config(tmp_path: Path, *, questions: bool) -> Config:
    config = chat_config(tmp_path, routeros=True)
    config.unifi_network = UnifiNetworkSettings(
        base_url="https://unifi.example", api_key=Secret("k"), questions=questions
    )
    return config


def test_questions_decides_for_chat_and_mcp_and_nothing_else(tmp_path: Path) -> None:
    for questions in (False, True):
        config = _config(tmp_path, questions=questions)
        for build in (build_chat_tools, build_operator_tools, build_shared_tools):
            names = [t.name for t in build(config)]
            assert names.count("unifi_status") == int(questions), build.__name__
        assert "unifi_status" not in {t.name for t in build_watch_tools(config)}
        for tier in ("open", "operator"):
            assert "unifi_status" not in {t.name for t in build_radio_tools(tier, config)}
        tool = next((t for t in build_chat_tools(config) if t.name == "unifi_status"), None)
        assert tool is None or not tool.mutating


def test_the_prompt_matches_the_tool(tmp_path: Path) -> None:
    on = build_system_prompt(_config(tmp_path, questions=True))
    off = build_system_prompt(_config(tmp_path, questions=False))
    assert "unifi_status" in on and "NO live-UniFi tool" not in on and "no live read" not in on
    assert "unifi_status" not in off and "NO live-UniFi tool" in off


def test_questions_must_be_a_boolean(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        '[unifi-network]\nbase_url = "https://unifi.example"\napi_key = "k"\nquestions = "yes"\n'
    )
    with pytest.raises(ConfigError, match="questions"):
        load_config(path)
