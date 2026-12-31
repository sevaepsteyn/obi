"""Feature 162: MCP over HTTP at ``/mcp``, driven by the MCP SDK's own client over real TLS."""

from __future__ import annotations

import json
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from obi.core.audit import _all_known_secrets
from obi.core.config import Config, ConfigError, Secret, _parse_web
from obi.core.inventory import InventoryEntry
from obi.core.models import DiscoveryState
from obi.core.toolset import OPERATOR_WRITE_TOOL_NAMES, build_shared_tools, build_tools
from obi.web.auth import FREE_ATTEMPTS
from obi.web.server import create_server
from tests.fakes import chat_config, save_inventory

TOKEN = "test-token-not-real"
PASSWORD = "correct horse battery"
INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}  # fmt: skip
ACCEPT = {"Accept": "application/json, text/event-stream"}


def _serve(tmp_path: Path, token: str | None) -> Iterator[tuple[str, Config]]:
    config = chat_config(tmp_path, routeros=False)
    save_inventory(
        config.inventory_path, [InventoryEntry("172.25.110.1", "gw", DiscoveryState.IDENTIFIED)]
    )
    export = tmp_path / "links.json"
    export.write_text(json.dumps({"generated_at": "x"}))
    server = create_server(
        bind="127.0.0.1", port=0, export_path=export, state_dir=tmp_path / "state",
        configs_app_config=config, password=Secret(PASSWORD),
        mcp_token=Secret(token) if token else None,
    )  # fmt: skip
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}", config
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[str, Config]]:
    yield from _serve(tmp_path, TOKEN)


def _post(base: str, token: str | None = TOKEN, **kwargs: Any) -> httpx.Response:
    headers = {**ACCEPT, **kwargs.pop("headers", {})}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    kwargs.setdefault("json", INIT)
    return httpx.post(f"{base}/mcp", headers=headers, verify=False, timeout=10.0, **kwargs)


def _session(base: str, fn: Callable[[ClientSession], Awaitable[Any]]) -> Any:
    async def _main() -> Any:
        import httpx2

        headers = {"Authorization": f"Bearer {TOKEN}"}
        async with (
            httpx2.AsyncClient(headers=headers, verify=False, timeout=10.0) as http,
            streamable_http_client(f"{base}/mcp", http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            return await fn(session)

    return anyio.run(_main)


def test_a_real_client_lists_and_calls_tools(served: tuple[str, Config]) -> None:
    base, config = served

    async def check(session: ClientSession) -> tuple[set[str], str]:
        listed = (await session.list_tools()).tools
        result = await session.call_tool("inventory_list", {"discovery_state": "any"})
        assert not result.is_error
        return {t.name for t in listed}, result.content[0].text  # type: ignore[union-attr]

    names, text = _session(base, check)
    assert names == {t.name for t in build_shared_tools(config)}
    assert "gw" in text


def test_the_shared_toolset_is_the_read_only_registry_without_the_audit_trail() -> None:
    names = {t.name for t in build_shared_tools()}
    assert names == {t.name for t in build_tools()} - {"audit_query"}
    assert not names & set(OPERATOR_WRITE_TOOL_NAMES)
    assert not any(t.mutating for t in build_shared_tools())


def test_an_excluded_tool_cannot_be_called_by_name(served: tuple[str, Config]) -> None:
    for name in ("audit_query", *OPERATOR_WRITE_TOOL_NAMES):
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": {}}}  # fmt: skip
        response = _post(served[0], json=call)
        assert "unknown tool" in response.text, name


def test_no_token_or_a_wrong_one_is_401(served: tuple[str, Config]) -> None:
    for token in (None, "wrong-token"):
        response = _post(served[0], token)
        assert response.status_code == 401
        assert response.headers["www-authenticate"].startswith("Bearer")
        assert TOKEN not in response.text


def test_cookie_and_token_do_not_open_each_others_door(served: tuple[str, Config]) -> None:
    base, _config = served
    with httpx.Client(base_url=base, verify=False, timeout=10.0) as client:
        bearer = {"Authorization": f"Bearer {TOKEN}"}
        assert client.get("/links.json", headers=bearer).status_code == 401
        assert client.post("/login", data={"password": PASSWORD}).status_code == 303
        assert client.get("/links.json").status_code == 200
        assert client.post("/mcp", json=INIT, headers=ACCEPT).status_code == 401
    assert _post(base, PASSWORD).status_code == 401


def test_wrong_tokens_are_throttled_without_locking_the_sign_in(
    served: tuple[str, Config],
) -> None:
    base, _config = served
    for _ in range(FREE_ATTEMPTS):
        assert _post(base, "wrong-token").status_code == 401
    throttled = _post(base)
    assert throttled.status_code == 429
    assert int(throttled.headers["retry-after"]) >= 1
    login = httpx.post(f"{base}/login", data={"password": PASSWORD}, verify=False, timeout=10.0)
    assert login.status_code == 303


def test_a_missing_token_header_never_counts_as_an_attempt(served: tuple[str, Config]) -> None:
    for _ in range(FREE_ATTEMPTS + 2):
        assert _post(served[0], None).status_code == 401
    assert _post(served[0]).status_code == 200


def test_get_is_405_and_a_foreign_origin_is_refused(served: tuple[str, Config]) -> None:
    base, _config = served
    bearer = {"Authorization": f"Bearer {TOKEN}", **ACCEPT}
    response = httpx.get(f"{base}/mcp", headers=bearer, verify=False, timeout=10.0)
    assert response.status_code == 405
    assert _post(base, headers={"Origin": "https://evil.example"}).status_code == 403


def test_bad_bodies_are_refused(served: tuple[str, Config]) -> None:
    base, _config = served
    assert _post(base, json=None, content=b"{nope").status_code == 400
    assert _post(base, json=None, content=b"x" * (1024 * 1024 + 1)).status_code == 413


def test_without_a_token_there_is_no_route(tmp_path: Path) -> None:
    for base, _config in _serve(tmp_path, None):
        assert _post(base).status_code == 401  # the workspace gate, like any unknown path
        with httpx.Client(base_url=base, verify=False, timeout=10.0) as client:
            client.post("/login", data={"password": PASSWORD})
            assert client.post("/mcp", json=INIT, headers=ACCEPT).status_code == 404


def test_the_token_is_validated_and_redacted(tmp_path: Path) -> None:
    for bad in ("short", "has a space", "n\u00f6n-ascii-token", 12345678):
        with pytest.raises(ConfigError) as error:
            _parse_web({"mcp_token": bad})
        assert str(bad) not in str(error.value)
    config = chat_config(tmp_path, routeros=False)
    config.web = _parse_web({"mcp_token": TOKEN})
    assert TOKEN in _all_known_secrets(config)
