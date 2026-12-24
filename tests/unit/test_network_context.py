"""Feature 154: the watcher and MCP clients get the operator's network file, as it is now."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from obi.chat.session import build_tool_context
from obi.core.audit import AuditTrail
from obi.core.prompt import WATCH_SYSTEM_PROMPT, watch_system_prompt
from obi.core.toolset import (
    RADIO_OPERATOR_TOOL_NAMES,
    WATCH_TOOL_NAMES,
    build_chat_tools,
    build_dispatch,
    build_operator_tools,
)
from obi.core.watch import run_cycle
from obi.core.watchstore import WatchStore
from obi.mcp.server import create_server
from tests.fakes import StubLLMClient, chat_config, text_response
from tests.unit.test_watch_unjudged import NOW, prime_cursor, seed_logs, watch_config

NOTES = "The relay site runs on solar; power goes out often."


def _watched_prompt(tmp_path: Path, network: Path | None) -> str:
    config = watch_config(tmp_path)
    config.chat.context_file = network
    config.memory.enabled = False
    seed_logs(
        config.logs.mirror_root, config.logs.db_path,
        [("core-1", NOW - timedelta(minutes=2), "interface,info", "link ether1 down")],
    )  # fmt: skip
    store = WatchStore(config.watch.watch_dir)
    prime_cursor(store)
    client = StubLLMClient([text_response("nothing")])
    audit = AuditTrail(config.audit_path)
    run_cycle(config, store, audit=audit, now=NOW, llm_client=client)
    return str(client.calls[0]["system"])


def test_the_watcher_has_the_file_and_may_not_hide_anything_because_of_it(tmp_path: Path) -> None:
    network = tmp_path / "network.md"
    network.write_text(NOTES)
    prompt = _watched_prompt(tmp_path, network)
    assert prompt == watch_system_prompt(NOTES) and prompt.startswith(WATCH_SYSTEM_PROMPT)
    assert NOTES in prompt and "never a reason to leave out" in prompt


def test_without_a_usable_file_the_watcher_runs_as_before(tmp_path: Path) -> None:
    for number, network in enumerate((None, tmp_path / "missing.md")):
        base = tmp_path / str(number)
        base.mkdir()
        assert _watched_prompt(base, network) == WATCH_SYSTEM_PROMPT


def _read(config: Any) -> str:
    return build_dispatch(build_tool_context(config), build_operator_tools())["read_me_first"]({})


def test_claude_reads_the_file_as_it_is_now(tmp_path: Path) -> None:
    config = chat_config(tmp_path)
    config.memory.enabled = False
    assert "no network file" in _read(config)
    network = tmp_path / "network.md"
    config.chat.context_file = network
    assert "not found" in _read(config)
    server = create_server(config)
    network.write_text(NOTES)
    assert NOTES in _read(config) and "NOT live" in _read(config)
    network.write_text("The hub moved.")
    assert "The hub moved." in _read(config) and NOTES not in _read(config)
    assert str(server.instructions).startswith("Before your first use of any other obi tool")


def test_only_mcp_clients_need_the_tool() -> None:
    name = "read_me_first"
    assert name in {t.name for t in build_operator_tools()}
    assert name not in {t.name for t in build_chat_tools()}
    assert name not in WATCH_TOOL_NAMES and name not in RADIO_OPERATOR_TOOL_NAMES
